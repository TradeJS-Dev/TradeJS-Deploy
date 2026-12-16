#!/usr/bin/env bash
set -Eeuo pipefail

# Only execute the reviewed SQL from the verified application cohort.
readonly source_file="${1:?Expected the packaged candle index SQL}"
readonly expected="015aa6ef88d72de7d716ddb0782b05010d33608471b0d125196067f157395387"
readonly scripts_dir="$(cd "$(dirname "$0")" && pwd)"
batch="$(mktemp)"
trap 'rm -f "$batch"' EXIT
cp "$source_file" "$batch"
digest="$(sha256sum "$batch")"
if [ "${digest%% *}" != "$expected" ]; then
  echo 'Unexpected candle index SQL in the incoming image' >&2
  exit 1
fi
cat "$scripts_dir/candle-compression.sql" >> "$batch"

docker exec -i -e 'PGOPTIONS=-c lock_timeout=2s -c statement_timeout=60s' \
  inv-timescale psql -X -U app -d app -v ON_ERROR_STOP=1 --single-transaction -f - < "$batch"
