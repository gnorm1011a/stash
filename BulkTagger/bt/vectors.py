"""Crash-safe, append-only vector stores.

Each `add()` writes one immutable numpy segment (temp file + atomic rename), so a
crash can never corrupt earlier data. `snapshot()` merges segments in memory (latest
segment wins per image id) and is cached until the directory changes.

Two flavours share one class:
  dense  one row per image          (clip: float16[512], phash: uint64)
  multi  0..n rows per image        (faces: float32[128] per detected face)
`scanned` records every image that was *attempted*, including failures / no-face
images, so they are not rescanned forever.
"""
import json
import os
import threading
import time
from pathlib import Path

import numpy as np

from . import config

COMPACT_AT = 48
_SEQ = 0
_SEQ_LOCK = threading.Lock()


class Snapshot:
    def __init__(self, ids, vecs, scanned, multi):
        self.ids = ids                      # int64 [rows]  image id per row
        self.vecs = vecs                    # ndarray [rows, ...] or None
        self.scanned = scanned              # sorted int64 array of every attempted id
        self.multi = multi
        self._row = None                    # dense: id -> row
        self._span = None                   # multi: id -> (start, end) into sorted rows
        if multi and len(ids):
            order = np.argsort(ids, kind='stable')
            self.ids, self.vecs = ids[order], vecs[order]
            u, start = np.unique(self.ids, return_index=True)
            end = np.r_[start[1:], len(self.ids)]
            self._span = {int(a): (int(b), int(c)) for a, b, c in zip(u, start, end)}
        elif not multi:
            self._row = {int(i): r for r, i in enumerate(ids.tolist())}

    def __len__(self):
        return len(self.scanned)

    def has(self, img):
        """Was this image scanned (successfully or not)?"""
        i = int(img)
        k = np.searchsorted(self.scanned, i)
        return k < len(self.scanned) and self.scanned[k] == i

    def missing(self, ids):
        return [i for i in ids if not self.has(i)]

    def dense(self, ids, dtype=np.float32):
        """(found_ids, matrix) for images that have a vector."""
        found = [int(i) for i in ids if int(i) in self._row]
        if not found:
            return [], np.zeros((0, 0), dtype)
        rows = [self._row[i] for i in found]
        return found, np.asarray(self.vecs[rows]).astype(dtype, copy=False)

    def faces(self, ids):
        """(face_img_ids, matrix) with one row per detected face."""
        owners, rows = [], []
        for i in ids:
            sp = self._span.get(int(i)) if self._span else None
            if sp:
                for r in range(sp[0], sp[1]):
                    owners.append(int(i))
                    rows.append(r)
        if not rows:
            return [], np.zeros((0, 0), np.float32)
        return owners, np.asarray(self.vecs[rows], dtype=np.float32)


class SegStore:
    def __init__(self, path, multi=False):
        self.dir = Path(path)
        self.multi = multi
        self._lock = threading.RLock()
        self._sig = None
        self._snap = None

    # ---- writing ----
    def add(self, ids, vecs=None, scanned=None):
        """Append a segment. `ids` has one entry per vec row; `scanned` lists every
        attempted image (defaults to ids)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        arrays = {'ids': np.asarray(list(ids), dtype=np.int64)}
        if vecs is not None and len(arrays['ids']):
            arrays['vecs'] = np.asarray(vecs)
        if scanned is not None:
            arrays['scanned'] = np.asarray(list(scanned), dtype=np.int64)
        with _SEQ_LOCK:
            global _SEQ
            while True:                     # Windows clock ticks are coarse: never reuse a name
                _SEQ += 1
                name = f'seg_{time.time_ns():020d}_{os.getpid()}_{_SEQ:06d}'
                tmp, final = self.dir / (name + '.tmp'), self.dir / (name + '.npz')
                if not final.exists() and not tmp.exists():
                    break
        with open(tmp, 'wb') as f:
            np.savez(f, **arrays)
        os.replace(tmp, final)

    # ---- reading ----
    def _segments(self):
        if not self.dir.exists():
            return []
        return sorted(self.dir.glob('seg_*.npz'))

    @staticmethod
    def _signature(segs):
        out = []
        for p in segs:
            st = p.stat()
            out.append((p.name, st.st_size, st.st_mtime_ns))
        return tuple(out)

    def snapshot(self):
        with self._lock:
            segs = self._segments()
            sig = self._signature(segs)
            if self._snap is not None and sig == self._sig:
                return self._snap
            snap = self._merge(segs)
            self._snap, self._sig = snap, sig
            if len(segs) > COMPACT_AT:
                self._compact(snap, segs)
            return snap

    def _merge(self, segs):
        parts, touched, seg_of = [], [], []
        for si, p in enumerate(segs):
            with np.load(p, allow_pickle=False) as z:
                ids = z['ids']
                vecs = z['vecs'] if 'vecs' in z.files else None
                sc = z['scanned'] if 'scanned' in z.files else ids
            parts.append((ids, vecs))
            t = np.union1d(ids, sc)
            touched.append(t)
            seg_of.append(np.full(len(t), si, np.int32))
        if not parts:
            return Snapshot(np.zeros(0, np.int64), None, np.zeros(0, np.int64), self.multi)
        t = np.concatenate(touched)
        s = np.concatenate(seg_of)
        order = np.argsort(t, kind='stable')
        t, s = t[order], s[order]
        last = np.r_[t[1:] != t[:-1], True]
        uniq, last_seg = t[last], s[last]
        keep_ids, keep_vecs = [], []
        for si, (ids, vecs) in enumerate(parts):
            if not len(ids) or vecs is None:
                continue
            pos = np.searchsorted(uniq, ids)
            m = last_seg[pos] == si
            if m.any():
                keep_ids.append(ids[m])
                keep_vecs.append(vecs[m])
        if keep_ids:
            ids = np.concatenate(keep_ids)
            vecs = np.concatenate(keep_vecs)
        else:
            ids, vecs = np.zeros(0, np.int64), None
        return Snapshot(ids, vecs, uniq, self.multi)

    def _compact(self, snap, segs):
        """Merge everything loaded so far into one segment, then drop the old ones."""
        try:
            self.add(snap.ids, snap.vecs, snap.scanned)
            for p in segs:
                p.unlink(missing_ok=True)
            self._sig = None
        except OSError:
            pass


# ---------------------------------------------------------------- stores

_STORES = {}
_LOCK = threading.Lock()


def get(kind):
    """kind in {'clip','phash','face'} -> SegStore (legacy JSON imported on first use)."""
    with _LOCK:
        st = _STORES.get(kind)
        if st is None:
            st = _STORES[kind] = SegStore(config.DATA / kind, multi=(kind == 'face'))
            _import_legacy(kind, st)
        return st


def _import_legacy(kind, st):
    src = {'clip': config.LEGACY_CLIP, 'face': config.LEGACY_FACE, 'phash': config.LEGACY_PHASH}[kind]
    if st._segments() or not src.exists():
        return
    d = json.load(open(src, encoding='utf-8'))
    scanned = [int(k) for k in d]
    if kind == 'clip':
        ids = [int(k) for k, v in d.items() if v]
        vecs = np.array([d[str(i)] for i in ids], dtype=np.float16) if ids else None
    elif kind == 'phash':
        ids = [int(k) for k, v in d.items() if v]
        vecs = np.array([int(d[str(i)], 16) for i in ids], dtype=np.uint64) if ids else None
    else:
        ids, rows = [], []
        for k, v in d.items():
            for e in v or []:
                ids.append(int(k))
                rows.append(e)
        vecs = np.array(rows, dtype=np.float32) if rows else None
    st.add(ids, vecs, scanned)
