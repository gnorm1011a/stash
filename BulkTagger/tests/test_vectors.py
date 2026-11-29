import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bt import config, vectors  # noqa: E402
from bt.vectors import SegStore  # noqa: E402


class DenseStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = SegStore(Path(self.tmp.name) / 'clip')

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty(self):
        s = self.st.snapshot()
        self.assertEqual(len(s), 0)
        self.assertFalse(s.has(1))

    def test_roundtrip_and_failures_are_scanned(self):
        v = np.eye(3, 4, dtype=np.float16)
        self.st.add([1, 2, 3], v, scanned=[1, 2, 3, 99])      # 99 attempted, failed
        s = self.st.snapshot()
        self.assertTrue(s.has(99))
        self.assertEqual(s.missing([1, 99, 100]), [100])
        found, m = s.dense([3, 99, 1])
        self.assertEqual(found, [3, 1])                        # 99 has no vector
        self.assertEqual(m.dtype, np.float32)
        np.testing.assert_allclose(m, v[[2, 0]].astype(np.float32))

    def test_latest_segment_wins(self):
        self.st.add([1, 2], np.array([[1, 0], [0, 1]], np.float16))
        self.st.add([2], np.array([[5, 5]], np.float16))
        found, m = self.st.snapshot().dense([1, 2])
        self.assertEqual(found, [1, 2])
        np.testing.assert_allclose(m[1], [5, 5])

    def test_cache_invalidates_on_new_segment(self):
        self.st.add([1], np.ones((1, 2), np.float16))
        a = self.st.snapshot()
        self.assertIs(a, self.st.snapshot())
        self.st.add([2], np.ones((1, 2), np.float16))
        self.assertTrue(self.st.snapshot().has(2))

    def test_compaction_preserves_data(self):
        for i in range(vectors.COMPACT_AT + 5):
            self.st.add([i], np.full((1, 2), i, np.float16))
        s = self.st.snapshot()
        self.assertEqual(len(s), vectors.COMPACT_AT + 5)
        self.assertLess(len(self.st._segments()), 5)           # compacted
        found, m = self.st.snapshot().dense([0, 52])
        np.testing.assert_allclose(m[:, 0], [0, 52])

    def test_phash_uint64_survives(self):
        st = SegStore(Path(self.tmp.name) / 'phash')
        big = np.array([2 ** 64 - 1, 12345], dtype=np.uint64)
        st.add([7, 8], big)
        _, m = st.snapshot().dense([7, 8], dtype=np.uint64)
        self.assertEqual(int(m[0]), 2 ** 64 - 1)


class MultiStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = SegStore(Path(self.tmp.name) / 'face', multi=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_faces_and_no_face_images(self):
        rows = np.arange(3 * 4, dtype=np.float32).reshape(3, 4)
        self.st.add([10, 10, 20], rows, scanned=[10, 20, 30])  # 30 scanned, no faces
        s = self.st.snapshot()
        owners, m = s.faces([10, 20, 30, 40])
        self.assertEqual(owners, [10, 10, 20])
        self.assertEqual(m.shape, (3, 4))
        self.assertTrue(s.has(30))
        self.assertFalse(s.has(40))

    def test_rescan_replaces_old_rows(self):
        self.st.add([10, 10], np.ones((2, 4), np.float32), scanned=[10])
        self.st.add([10], np.zeros((1, 4), np.float32), scanned=[10])
        owners, m = self.st.snapshot().faces([10])
        self.assertEqual(owners, [10])
        self.assertEqual(float(m.sum()), 0.0)


class LegacyImport(unittest.TestCase):
    def test_imports_json_once_without_touching_source(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / 'c.json').write_text(json.dumps({'1': [0.5, 0.5], '2': [], '3': [1.0, 0.0]}))
            (d / 'p.json').write_text(json.dumps({'1': 'ffffffffffffffff', '2': None}))
            (d / 'f.json').write_text(json.dumps({'1': [[0.1] * 4, [0.2] * 4], '2': []}))
            old = (config.DATA, config.LEGACY_CLIP, config.LEGACY_PHASH, config.LEGACY_FACE)
            before = {p: p.read_bytes() for p in d.glob('*.json')}
            try:
                config.DATA = d / 'data'
                config.LEGACY_CLIP, config.LEGACY_PHASH, config.LEGACY_FACE = d / 'c.json', d / 'p.json', d / 'f.json'
                vectors._STORES.clear()
                c = vectors.get('clip').snapshot()
                self.assertTrue(c.has(2))                      # failure remembered
                self.assertEqual(c.dense([1, 2, 3])[0], [1, 3])
                _, m = vectors.get('phash').snapshot().dense([1], dtype=np.uint64)
                self.assertEqual(int(m[0]), 2 ** 64 - 1)
                owners, fm = vectors.get('face').snapshot().faces([1, 2])
                self.assertEqual(owners, [1, 1])
                self.assertTrue(vectors.get('face').snapshot().has(2))
                n = len(vectors.get('clip')._segments())
                vectors._STORES.clear()
                vectors.get('clip')                            # second import must be a no-op
                self.assertEqual(len(vectors.get('clip')._segments()), n)
                self.assertEqual(before, {p: p.read_bytes() for p in d.glob('*.json')})
            finally:
                config.DATA, config.LEGACY_CLIP, config.LEGACY_PHASH, config.LEGACY_FACE = old
                vectors._STORES.clear()


@unittest.skipUnless(os.environ.get('BT_LIVE'), 'set BT_LIVE=1 to hit the real Stash (read-only)')
class LiveReadOnly(unittest.TestCase):
    def test_catalog(self):
        from bt import catalog
        c = catalog.get(force=True)
        self.assertGreater(len(c['tags']), 100)
        self.assertGreater(len(c['performers']), 1000)
        tags = {t['id']: t for t in c['tags']}
        deep = [t['id'] for t in c['tags'] if len(catalog.ancestors(t['id'], tags)) > len(t['p'])]
        self.assertGreater(len(deep), 0)                       # multi-level hierarchy exists


if __name__ == '__main__':
    unittest.main()
