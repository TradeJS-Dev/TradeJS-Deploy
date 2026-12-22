import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest


def load(name):
    script = Path(__file__).resolve().parents[1] / 'scripts' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


redis = load('redis-retention')
journal = load('vacuum-journal')
NOW = dt.datetime(2026, 12, 22, 12, tzinfo=dt.timezone.utc)


class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def backup(self, stamp):
        path = self.root / f'dump-{stamp}.rdb'
        path.write_bytes(stamp.encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        path.with_suffix('.rdb.sha256').write_text(f'{digest}  {path}\n')
        path.with_suffix('.rdb.meta.json').write_text(json.dumps({
            'schema': 'tradejs-redis-backup/v1', 'createdAt': stamp,
            'sourceDir': '/data', 'sourceDbfilename': 'dump.rdb',
        }))
        return path

    def test_calendar_window_latest_each_day_and_sidecars(self):
        expired = self.backup('20261215T205959Z')  # 23:59:59 MSK
        oldest = self.backup('20261215T210000Z')  # 00:00 on the 16th
        for day in range(17, 22):
            self.backup(f'202612{day}T120000Z')
        earlier = self.backup('20261221T231234Z')
        fresh = self.backup('20261222T115959Z')
        os.utime(fresh, (1, 1))
        unrelated = self.root / 'dump-unrelated.rdb'
        unrelated.write_text('leave alone')
        preview = redis.retain(self.root, 7, NOW)
        self.assertEqual(preview['remove'], [expired.name, earlier.name])
        self.assertTrue(expired.exists() and earlier.exists())
        result = redis.retain(self.root, 7, NOW, '20261222T115959Z')
        self.assertEqual(len(result['keep']), 7)
        self.assertEqual(result['keep'][0], oldest.name)
        self.assertEqual(result['keep'][-1], fresh.name)
        self.assertEqual(len(list(self.root.iterdir())), 7 * 3 + 1)
        self.assertTrue(unrelated.exists())
        self.assertEqual(redis.retain(self.root, 7, NOW, '20261222T115959Z')['remove'], [])

    def test_bad_checksum_or_metadata_stops_all_deletion(self):
        expired = self.backup('20261210T120000Z')
        fresh = self.backup('20261222T120000Z')
        fresh.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            redis.retain(self.root, 7, NOW, '20261222T120000Z')
        fresh.with_suffix('.rdb.meta.json').unlink()
        with self.assertRaises(FileNotFoundError):
            redis.retain(self.root, 7, NOW, '20261222T120000Z')
        self.assertTrue(expired.exists())

    def test_missing_dates_do_not_extend_window_and_verify_must_be_latest(self):
        expired = self.backup('20261210T120000Z')
        self.backup('20261222T120000Z')
        with self.assertRaisesRegex(ValueError, 'newest'):
            redis.retain(self.root, 7, NOW, '20261210T120000Z')
        self.assertTrue(expired.exists())
        self.assertEqual(redis.retain(self.root, 7, NOW)['remove'], [expired.name])

    def test_linked_files_are_never_removed(self):
        other = self.root / 'other'
        other.write_text('protected')
        (self.root / 'dump-20261210T120000Z.rdb').symlink_to(other)
        self.backup('20261222T120000Z')
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            redis.retain(self.root, 7, NOW, '20261222T120000Z')
        self.assertEqual(other.read_text(), 'protected')

    def test_protects_journal_spanning_the_cutoff(self):
        now = int(NOW.timestamp())
        first = now - 15 * 86400
        archive = self.root / f"system@{'a'*32}-{'0'*16}-{first * 1000000:016x}.journal"
        archive.touch()
        os.utime(archive, (now, now - 13 * 86400))
        self.assertGreater(journal.vacuum_age(self.root, now), now - first)
        os.utime(archive, (now, now - 14 * 86400 - 10))
        self.assertLess(journal.vacuum_age(self.root, now), now - first)
        self.assertGreaterEqual(journal.vacuum_age(self.root, now), 14 * 86400)


if __name__ == '__main__':
    unittest.main()
