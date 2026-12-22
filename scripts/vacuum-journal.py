"""Vacuum persistent systemd journals without dropping entries from the last 14 days."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import time


RETENTION = 14 * 86400


def vacuum_age(directory, now):
    # journalctl may age an entire archive by its FIRST record. If an archive
    # spans the cutoff, move the cutoff back to protect all its recent entries.
    cutoff = now - RETENTION
    for archive in directory.glob('*@*.journal*'):
        match = re.fullmatch(r'.+@[0-9a-f]{32}-[0-9a-f]{16}-([0-9a-f]{16})\.journal', archive.name)
        if archive.is_symlink() or not match:
            raise ValueError(f'Unexpected journal archive: {archive.name}')
        if archive.stat().st_mtime >= now - RETENTION:
            first = int(match[1], 16) / 1_000_000
            cutoff = min(cutoff, first)
    # Allow for time between inspecting the directory and starting journalctl.
    return int(now - cutoff) + 60


def vacuum(dry_run=False):
    machine_id = Path('/etc/machine-id').read_text().strip()
    if not re.fullmatch('[a-f0-9]{32}', machine_id):
        raise ValueError('Invalid machine ID')
    directory = Path('/var/log/journal') / machine_id
    if not directory.is_dir():
        print('No persistent system journal')
        return
    if directory.resolve() != directory:
        raise ValueError('Unexpected journal directory')
    if not dry_run:
        subprocess.run(['journalctl', '--rotate'], check=True, timeout=60)
    age = vacuum_age(directory, time.time())
    command = ['journalctl', f'--directory={directory}', f'--vacuum-time={age}s']
    if dry_run:
        print('Dry run:', command[-1])
    else:
        subprocess.run(command, check=True, timeout=60, env={**os.environ, 'LC_ALL': 'C'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    vacuum(parser.parse_args().dry_run)
