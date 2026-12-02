"""Per-label CLIP threshold calibration — existing Stash tags are ground truth.

For every CLIP_LABELS entry, score all clip-scanned images against its text vec,
split into tagged (positive) vs untagged (negative) sets, and sweep a threshold
grid for best F1. Writes BulkTagger/clip_thresh.json; serve_suite consults it in
clip_suggest/_pred_of_vec (mtime-watched — rerun applies without restart).

Usage: python scripts/clip_calibrate.py [--min-pos 8]
Labels with < --min-pos tagged images keep the global default and are flagged.
"""
import sys, json, random, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from serve_suite import (CLIP_LABELS, CLIP_CATS, CVEC_PATH, CTEXT_PATH, BULK_DIR,
                         all_tags, gql, _load_json)
import numpy as np

THRESH_PATH = BULK_DIR / 'clip_thresh.json'
MIN_POS = 8
if '--min-pos' in sys.argv:
    MIN_POS = int(sys.argv[sys.argv.index('--min-pos') + 1])

GRID = np.round(np.arange(0.05, 0.40, 0.005), 3)      # threshold sweep
NEG_CAP, POS_CAP = 1200, 300
random.seed(7)


def img_tag_map(ids):
    """{img: set(tag_id)} — real tags UNION performer-inherited tags. Performer
    tags are curated ground truth too — they massively grow the positive sets
    for appearance labels (hair/ethnicity/tits-type)."""
    out, pids = {}, set()
    for i in range(0, len(ids), 400):
        d = gql('query($ids:[Int!]){ findImages(image_ids:$ids, filter:{per_page:-1}) '
                '{ images { id tags { id } performers { id } } } }',
                {'ids': [int(x) for x in ids[i:i + 400]]})
        for im in (((d or {}).get('data') or {}).get('findImages') or {}).get('images') or []:
            out[str(im['id'])] = {str(t['id']) for t in im.get('tags') or []}
            out[str(im['id']) + '#p'] = [str(p['id']) for p in im.get('performers') or []]
            pids.update(out[str(im['id']) + '#p'])
    pt = {}
    pl = list(pids)
    for i in range(0, len(pl), 400):
        d = gql('query($ids:[Int!]){ findPerformers(performer_ids:$ids, filter:{per_page:-1}) '
                '{ performers { id tags { id } } } }', {'ids': [int(x) for x in pl[i:i + 400]]})
        for p in (((d or {}).get('data') or {}).get('findPerformers') or {}).get('performers') or []:
            pt[str(p['id'])] = {str(t['id']) for t in p.get('tags') or []}
    for img in list(out):
        if img.endswith('#p'):
            continue
        for pid in out.get(img + '#p', []):
            out[img] |= pt.get(pid, set())
        del out[img + '#p']
    return out


def best_threshold(pos, neg):
    """max-F1 point on GRID → (floor, prec, rec, f1). Empty pos → None."""
    if not len(pos):
        return None
    pos, neg = np.array(pos), np.array(neg) if len(neg) else np.array([0.0])
    best = (0.10, 0.0, 0.0, 0.0)
    for t in GRID:
        tp = int((pos >= t).sum()); fp = int((neg >= t).sum())
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / len(pos)
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        if f1 > best[3]:
            best = (float(t), prec, rec, f1)
    return best


def main():
    t0 = time.time()
    vecs = _load_json(CVEC_PATH, {})
    tvecs = _load_json(CTEXT_PATH, {})
    if not vecs or not tvecs:
        sys.exit('need clip_vecs.json + clip_text.json — run a CLIP scan first')
    ids = sorted((i for i in vecs if isinstance(vecs[i], list) and len(vecs[i]) == 512), key=int)
    print(f'skipping {len(vecs) - len(ids)} malformed vec entries')
    imat = np.array([vecs[i] for i in ids], dtype=np.float32)
    tags = list(tvecs)
    tmat = np.array([tvecs[t]['vec'] for t in tags], dtype=np.float32)
    sims = imat @ tmat.T                                   # N × n_labels

    name2id = {v['name'].lower(): k for k, v in all_tags().items()}
    itm = img_tag_map(ids)
    print(f'{len(ids)} scanned imgs, {len(tags)} labels, tags fetched in {time.time()-t0:.0f}s')

    out = {'_meta': {'imgs': len(ids), 'labels': len(tags), 'min_pos': MIN_POS,
                     'generated': time.strftime('%Y-%m-%d %H:%M')}}
    rows = []
    for j, tag in enumerate(tags):
        cat = tvecs[tag]['cat']
        tid = name2id.get(tag.lower())
        pos_ix = [k for k, i in enumerate(ids) if tid and tid in itm.get(i, set())]
        if len(pos_ix) > POS_CAP:
            pos_ix = random.sample(pos_ix, POS_CAP)
        neg_ix = [k for k, i in enumerate(ids) if not tid or tid not in itm.get(i, set())]
        if len(neg_ix) > NEG_CAP:
            neg_ix = random.sample(neg_ix, NEG_CAP)
        pos = sims[pos_ix, j] if pos_ix else []
        neg = sims[neg_ix, j] if neg_ix else []
        b = best_threshold(pos, neg)
        if b is None or len(pos_ix) < MIN_POS:
            rows.append((tag, cat, len(pos_ix), None, None, None, None,
                         'no tag' if not tid else ('no data' if b is None else 'few pos')))
            continue
        floor, prec, rec, f1 = b
        warn = 'noisy' if f1 < 0.55 else ('weak' if f1 < 0.7 else '')
        out[tag] = {'floor': floor, 'cat': cat, 'pos': len(pos_ix),
                    'prec': round(prec, 3), 'rec': round(rec, 3), 'f1': round(f1, 3)}
        if warn:
            out[tag]['warn'] = warn
        rows.append((tag, cat, len(pos_ix), floor, prec, rec, f1, warn))

    tmp = THRESH_PATH.with_suffix('.tmp')
    json.dump(out, open(tmp, 'w', encoding='utf-8'))
    tmp.replace(THRESH_PATH)
    # report — worst performers first, then the skipped ones
    scored = [r for r in rows if r[3] is not None]
    skipped = [r for r in rows if r[3] is None]
    print(f'\n{"label":28s} {"cat":12s} {"pos":>4s} {"floor":>6s} {"prec":>6s} {"rec":>6s} {"f1":>6s}  flag')
    for tag, cat, n, fl, pr, rc, f1, w in sorted(scored, key=lambda r: r[6]):
        print(f'{tag:28s} {cat:12s} {n:4d} {fl:6.3f} {pr:6.2f} {rc:6.2f} {f1:6.2f}  {w}')
    print(f'\n{len(scored)} labels calibrated, {len(skipped)} skipped:')
    for tag, cat, n, *_ , w in skipped:
        print(f'  {tag:28s} {cat:12s} pos={n:<4d} {w}')
    print(f'\nwrote {THRESH_PATH} in {time.time()-t0:.0f}s')


if __name__ == '__main__':
    main()
