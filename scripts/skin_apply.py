"""Apply skin-tone CLIP predictions to all clip-scanned images.

skin axis (exclusive): argmax winner must clear its calibrated floor
(clip_thresh.json, else 0.17 default) + the margin. 'black skin' coverage is
the ethnicity axis — emits 'Black Woman' when that argmax wins.

Dry-run by default; --apply writes via bulkImageUpdate mode=ADD (atomic,
idempotent — existing tags are no-ops). --max N caps the images processed.
"""
import sys, json, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from serve_suite import (CLIP_LABELS, CVEC_PATH, CTEXT_PATH, _load_json,
                         clip_thresh, gql, CLIP_MARGIN)
import numpy as np

APPLY = '--apply' in sys.argv
MAXN = int(sys.argv[sys.argv.index('--max') + 1]) if '--max' in sys.argv else None
SKIN = [t for c, t, _ in CLIP_LABELS if c == 'skin']
BLACK_WOMAN = 'Black Woman'
DEF_FLOOR = 0.17   # uncalibrated skin labels — sits between measured floors


def main():
    vecs = _load_json(CVEC_PATH, {})
    tvecs = _load_json(CTEXT_PATH, {})
    th = clip_thresh()
    ids = sorted(vecs, key=int)
    if MAXN:
        ids = ids[:MAXN]
    imat = np.array([vecs[i] for i in ids], dtype=np.float32)
    tags = list(tvecs)
    tmat = np.array([tvecs[t]['vec'] for t in tags], dtype=np.float32)
    sims = imat @ tmat.T
    skin_ix = [tags.index(t) for t in SKIN]
    eth_ix = [i for i, t in enumerate(tags) if tvecs[t]['cat'] == 'ethnicity']
    bw_ix = tags.index(BLACK_WOMAN)

    adds = {}   # tag -> [imgs]
    abstain = 0
    for k, i in enumerate(ids):
        row = sims[k]
        s = sorted(((row[j], j) for j in skin_ix), reverse=True)
        best_s, best_j = s[0]
        runner = s[1][0] if len(s) > 1 else -1
        tag = tags[best_j]
        floor = (th.get(tag) or {}).get('floor') or DEF_FLOOR
        hit = []
        if best_s >= floor and (best_s - runner) >= CLIP_MARGIN:
            hit.append(tag)
        # black-skin coverage lives on the ethnicity axis
        e = sorted(((row[j], j) for j in eth_ix), reverse=True)
        efloor = (th.get(BLACK_WOMAN) or {}).get('floor') or DEF_FLOOR
        if e[0][1] == bw_ix and e[0][0] >= efloor and \
           (e[0][0] - (e[1][0] if len(e) > 1 else -1)) >= CLIP_MARGIN:
            hit.append(BLACK_WOMAN)
        if not hit:
            abstain += 1
        for t in hit:
            adds.setdefault(t, []).append(i)

    total = sum(len(v) for v in adds.values())
    print(f'{len(ids)} images scored | {abstain} abstained | {total} tag writes queued')
    for t in SKIN + [BLACK_WOMAN]:
        v = adds.get(t, [])
        fl = (th.get(t) or {}).get('floor')
        print(f'  {t:16s} floor={fl or DEF_FLOOR:.2f}{"*" if not fl else " "}  -> {len(v)} imgs   sample: {v[:5]}')
    if not APPLY:
        print('\ndry run — pass --apply to write')
        return

    name2id = {t: None for t in SKIN + [BLACK_WOMAN]}
    d = gql('{ findTags(filter:{per_page:-1}) { tags { id name } } }')
    for t in d['data']['findTags']['tags']:
        if t['name'] in name2id:
            name2id[t['name']] = t['id']
    t0 = time.time()
    for t, imgs in adds.items():
        tid = name2id[t]
        for i in range(0, len(imgs), 200):
            r = gql('mutation($in:BulkImageUpdateInput!){ bulkImageUpdate(input:$in) { id } }',
                    {'in': {'ids': [int(x) for x in imgs[i:i + 200]],
                            'tag_ids': {'mode': 'ADD', 'ids': [int(tid)]}}})
            if r.get('errors'):
                print('  !!', t, r['errors'])
        print(f'  applied {t} -> {len(imgs)} imgs')
    print(f'done in {time.time()-t0:.0f}s')


if __name__ == '__main__':
    main()
