#!/usr/bin/env bash
set -euo pipefail

backup_root="${REDIS_BACKUP_DIR:-$HOME/backups/redis}"
retention_days="${REDIS_BACKUP_RETENTION_DAYS:-7}"
if [[ ! "$retention_days" =~ ^[1-9][0-9]*$ ]]; then
  printf 'Redis backup retention must be a positive number of days\n' >&2
  exit 1
fi
redis_image="ghcr.io/tradejs-dev/tradejs-redis-stack:4029b3b618010c6b2ba65071ddc15ad6c246fa0e"
redis_container="${REDIS_CONTAINER:-inv-redis}"
persistent_count_script="local cursor='0'; local count=0; repeat local result=redis.call('SCAN', cursor, 'COUNT', 1000); cursor=result[1]; for _, key in ipairs(result[2]) do if redis.call('PTTL', key) == -1 then count=count+1 end end until cursor == '0'; return count"
verify=false
mptcp_sysctls=()
# Docker Desktop has no MPTCP sysctl; production runs on the Linux Docker host.
if [ -e /proc/sys/net/mptcp/enabled ]; then
  mptcp_sysctls=(--sysctl net.mptcp.enabled=0)
fi

for argument in "$@"; do
  case "$argument" in
    --verify)
      verify=true
      ;;
    *)
      printf 'Unsupported redis-backup argument: %s\n' "$argument" >&2
      exit 1
      ;;
  esac
done
if [[ ! "$redis_container" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  printf 'Invalid Redis container name: %s\n' "$redis_container" >&2
  exit 1
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$backup_root"
backup_root="$(cd -- "$backup_root" && pwd -P)"
# All backup callers (scheduled, deploy and runtime control) share this lock.
# The shell keeps the locked file description open, including on macOS without flock(1).
exec 9>>"$backup_root/.redis-backup.lock"
python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup_path="$backup_root/dump-$timestamp.rdb"
for suffix in "" .sha256 .meta.json; do
  if [[ -e "$backup_path$suffix" || -L "$backup_path$suffix" ]]; then
    echo "Redis backup already exists for $timestamp" >&2
    exit 1
  fi
done
source_dir="$(
  docker exec "$redis_container" redis-cli --raw CONFIG GET dir | sed -n '2p'
)"
source_dbfilename="$(
  docker exec "$redis_container" redis-cli --raw CONFIG GET dbfilename | sed -n '2p'
)"
if [[ ! "$source_dir" =~ ^/[A-Za-z0-9_./-]+$ ]]; then
  printf 'Invalid Redis persistence directory: %s\n' "$source_dir" >&2
  exit 1
fi
if [[ ! "$source_dbfilename" =~ ^[A-Za-z0-9._-]+$ ]]; then
  printf 'Invalid Redis RDB filename: %s\n' "$source_dbfilename" >&2
  exit 1
fi
if [ "$source_dir" != /data ] || [ "$source_dbfilename" != dump.rdb ]; then
  printf 'Redis persistence must use /data/dump.rdb, got %s/%s\n' \
    "$source_dir" "$source_dbfilename" >&2
  exit 1
fi
source_dbsize="$(docker exec "$redis_container" redis-cli --raw DBSIZE)"
source_persistent_keys="$(
  docker exec "$redis_container" redis-cli --raw EVAL "$persistent_count_script" 0
)"
snapshot_dbsize="$source_dbsize"
snapshot_persistent_keys="$source_persistent_keys"
last_save_before="$(docker exec "$redis_container" redis-cli --raw LASTSAVE)"
while [ "$(date +%s)" -le "$last_save_before" ]; do
  sleep 1
done
docker exec "$redis_container" redis-cli BGSAVE >/dev/null
snapshot_ready=false
for _attempt in $(seq 1 120); do
  in_progress="$(docker exec "$redis_container" redis-cli --raw INFO persistence | tr -d '\r' | sed -n 's/^rdb_bgsave_in_progress://p')"
  last_save_after="$(docker exec "$redis_container" redis-cli --raw LASTSAVE)"
  last_status="$(docker exec "$redis_container" redis-cli --raw INFO persistence | tr -d '\r' | sed -n 's/^rdb_last_bgsave_status://p')"
  if [ "$in_progress" = "0" ] && \
    [ "$last_status" = "ok" ] && \
    [ "$last_save_after" -gt "$last_save_before" ]
  then
    snapshot_ready=true
    break
  fi
  sleep 1
done
if [ "$snapshot_ready" != "true" ]; then
  printf 'Redis BGSAVE did not produce a new snapshot: before=%s after=%s status=%s in_progress=%s\n' \
    "$last_save_before" "${last_save_after:-unknown}" "${last_status:-unknown}" \
    "${in_progress:-unknown}" >&2
  exit 1
fi
# Keep failed or interrupted restore drills out of the published collection.
stage="$(mktemp -d "$backup_root/.pending-XXXXXXXX")"
pending="$stage/dump-$timestamp.rdb"
drill_id=""
cleanup() {
  if [[ -n "$drill_id" ]]; then
    docker rm -f "$drill_id" >/dev/null 2>&1 || true
  fi
  rm -f -- "$pending" "$pending.sha256" "$pending.meta.json"
  rmdir "$stage"
}
trap cleanup EXIT
docker cp "$redis_container:$source_dir/$source_dbfilename" "$pending"
digest="$(sha256sum "$pending")"
printf '%s  %s\n' "${digest%% *}" "$backup_path" > "$pending.sha256"
docker run ${mptcp_sysctls[@]+"${mptcp_sysctls[@]}"} --rm --user 0 --entrypoint redis-check-rdb \
  -v "$stage:/backup:ro" \
  "$redis_image" "/backup/$(basename "$pending")" >/dev/null

if [ "$verify" = true ]; then
  drill_id="$(docker run ${mptcp_sysctls[@]+"${mptcp_sysctls[@]}"} -d --name "inv-redis-restore-drill-$timestamp" --user 0 \
    -v "$pending:/data/dump.rdb:ro" "$redis_image" \
    redis-stack-server --dir /data --dbfilename dump.rdb \
    --appendonly no)"
  restored=false
  attempt=0
  while [ "$attempt" -lt "${REDIS_RESTORE_WAIT_ATTEMPTS:-300}" ]; do
    attempt=$((attempt + 1))
    if docker exec "$drill_id" redis-cli ping | grep -q PONG; then
      restored=true
      break
    fi
    sleep 1
  done
  [ "$restored" = "true" ] || {
    docker logs "$drill_id"
    echo "Redis restore drill failed" >&2
    exit 1
  }
  restored_dbsize="$(docker exec "$drill_id" redis-cli --raw DBSIZE)"
  restored_persistent_keys="$(
    docker exec "$drill_id" redis-cli --raw EVAL "$persistent_count_script" 0
  )"
  snapshot_dbsize="$restored_dbsize"
  snapshot_persistent_keys="$restored_persistent_keys"
  if [ "$source_persistent_keys" -gt 0 ] && \
    [ "$restored_persistent_keys" -eq 0 ]
  then
    printf 'Redis restore drill loaded no persistent keys from a non-empty source: source=%s (DBSIZE source=%s restored=%s)\n' \
      "$source_persistent_keys" "$source_dbsize" "$restored_dbsize" >&2
    exit 1
  fi
  if [ "$restored_persistent_keys" != "$source_persistent_keys" ]; then
    printf 'Redis snapshot/live persistent-key drift: source=%s restored=%s (DBSIZE source=%s restored=%s)\n' \
      "$source_persistent_keys" "$restored_persistent_keys" \
      "$source_dbsize" "$restored_dbsize" >&2
  fi
  docker rm -f "$drill_id" >/dev/null
  drill_id=""
fi

printf '{"schema":"tradejs-redis-backup/v1","createdAt":"%s","dbSize":%s,"persistentKeyCount":%s,"sourceDir":"%s","sourceDbfilename":"%s"}\n' \
  "$timestamp" "$snapshot_dbsize" "$snapshot_persistent_keys" \
  "$source_dir" "$source_dbfilename" \
  > "$pending.meta.json"

mv "$pending.sha256" "$backup_path.sha256"
mv "$pending.meta.json" "$backup_path.meta.json"
mv "$pending" "$backup_path"
if [ "$verify" = true ]; then
  python3 "$script_dir/redis-retention.py" "$backup_root" "$retention_days" --verified "$timestamp" >&2
fi
echo "$backup_path"
