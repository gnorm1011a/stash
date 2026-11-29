"""Paths and settings. Override the Stash URL with the STASH_URL env var."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # .../BulkTagger
REPO = ROOT.parent                                      # .../Stash
DATA = ROOT / 'data'
APP_DIR = ROOT / 'app'
LEGACY_HTML = ROOT / 'bulk.html'

STASH = os.environ.get('STASH_URL', 'http://192.168.0.31:9999').rstrip('/')

# legacy JSON vector caches (imported once into the numpy stores, never modified)
LEGACY_CLIP = ROOT / 'clip_vecs.json'
LEGACY_FACE = ROOT / 'face_vecs.json'
LEGACY_PHASH = ROOT / 'phash.json'
CLIP_TEXT = ROOT / 'clip_text.json'

FACE_NPZ = Path(os.environ.get(
    'FACE_NPZ', r'M:\Apps\stash\config\plugins\community\star_identifier\star-identifier-encodings\star-identifier-encodings.npz'))

MAX_POOL = 20000
MAX_GROUP_N = 6000          # pairwise clustering ceiling (memory: n^2/2 float64)
APPLY_CHUNK = 20            # images per bulkImageUpdate call (Stash costs ~0.3-0.4 s/image)
