"""Keep the newest complete TradeJS Redis snapshot per Moscow calendar day."""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from zoneinfo import ZoneInfo


MOSCOW = ZoneInfo('Europe/Moscow')
NAME = re.compile(r'dump-([0-9]{8}T[0-9]{6}Z)\.rdb')


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise ValueError(f'Unsafe or empty backup file: {path.name}')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def check_backup(path, timestamp):
    checksum = path.with_suffix('.rdb.sha256')
    metadata = path.with_suffix('.rdb.meta.json')
    files = {file: identity(file) for file in (path, checksum, metadata)}
    meta = json.loads(metadata.read_text())
    if (meta.get('schema') != 'tradejs-redis-backup/v1' or meta.get('createdAt') != timestamp
            or meta.get('sourceDir') != '/data' or meta.get('sourceDbfilename') != 'dump.rdb'):
        raise ValueError(f'Invalid snapshot metadata: {path.name}')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    if checksum.read_text().rstrip('\n') != f'{digest.hexdigest()}  {path}':
        raise ValueError(f'Invalid snapshot checksum: {path.name}')
    return files


def retain(root, days, now, verified=None):
    if days < 1:
        raise ValueError('Retention must be positive')
    first = now.astimezone(MOSCOW).date() - dt.timedelta(days=days - 1)
    bundles = {}
    keep = {}
    for path in sorted(root.glob('dump-*.rdb')):
        match = NAME.fullmatch(path.name)
        if not match:
            continue
        stamp = match[1]
        created = dt.datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc)
        if created > now:
            raise ValueError(f'Future snapshot: {path.name}')
        bundles[path] = check_backup(path, stamp)
        day = created.astimezone(MOSCOW).date()
        if day >= first:
            # UTC names sort chronologically even across local midnight.
            keep[day] = path

    remove = [p for p in bundles if p not in keep.values()]
    if verified is not None:
        newest = root / f'dump-{verified}.rdb'
        if not bundles or newest != max(bundles) or newest not in keep.values():
            raise ValueError('The verified snapshot must be the newest retained backup')
        for files in bundles.values():
            if any(identity(p) != original for p, original in files.items()):
                raise ValueError('Backup changed during retention checks')
        for path in remove:
            for file in bundles[path]:
                file.unlink()

    return {'dryRun': verified is None, 'keep': [p.name for p in keep.values()],
            'remove': [p.name for p in remove]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('days', type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--verified', help='UTC timestamp from the calling restore drill')
    args = parser.parse_args()
    root = args.directory.resolve(strict=True)
    if args.verified is not None:
        # Only the backup script should apply a plan, under its original lock.
        if not os.path.samestat(os.fstat(9), (root / '.redis-backup.lock').stat()):
            raise ValueError('Backup lock required')
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print(json.dumps(retain(root, args.days, dt.datetime.now(dt.timezone.utc), args.verified)))
