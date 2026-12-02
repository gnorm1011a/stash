"""
Stash image tools suite — one server, multiple tools.

Routes:
    /                  launcher page
    /compare/*         Face Restoration Comparison (Reimaging dir, static)
    /review            Face Match Review app (FaceReview/review.html)
    /review/manifest   pending review queue JSON
    /review/decision   POST {img, action, pid?} -> apply tag / blacklist / undo
    /img/<id>          proxy Stash image endpoint
    /perf/<id>         proxy Stash performer avatar endpoint

Rebuild review queue:
    python serve_suite.py --rebuild

Run:
    python serve_suite.py            (port 8777)
"""

import json
import os
import sys
import io
import time
import urllib.request
import urllib.error
import mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

STASH = 'http://192.168.0.31:9999'
PORT = 8777
REPO = Path(r'M:\Files\Repositories\Personal\Stash')
REIMAGING_DIR = REPO / 'Reimaging'
REVIEW_DIR = REPO / 'FaceReview'
BULK_DIR = REPO / 'BulkTagger'
QUEUE_PATH = REVIEW_DIR / 'queue.json'
JOURNAL_PATH = REVIEW_DIR / 'decisions.jsonl'
STATE_PATH = REVIEW_DIR / 'state.json'
REJ_PATH = Path(r'M:\Apps\stash\config\plugins\community\star_identifier\star-identifier-encodings\face_rejects.json')
TMP = Path(r'C:\Users\adam\AppData\Local\Temp')


def gql(q, v=None):
    r = urllib.request.Request(STASH + '/graphql',
        data=json.dumps({'query': q, 'variables': v or {}}).encode(),
        headers={'Content-Type': 'application/json'})
    for a in range(4):
        try:
            return json.loads(urllib.request.urlopen(r).read())
        except Exception:
            if a == 3:
                raise
            time.sleep(2 * (a + 1))


def load_rejects():
    return json.load(open(REJ_PATH, encoding='utf-8'))


def save_rejects(rej):
    json.dump(rej, open(REJ_PATH, 'w', encoding='utf-8'))
    try:
        json.dump(rej, open(TMP / 'face_rejects.json', 'w', encoding='utf-8'))
    except Exception:
        pass


def journal(entry):
    entry['ts'] = time.time()
    with open(JOURNAL_PATH, 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry) + '\n')


def load_journal():
    out = []
    if JOURNAL_PATH.exists():
        for line in open(JOURNAL_PATH, encoding='utf-8'):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def image_stacks():
    """Per-image decision stacks; undo pops the last entry."""
    stacks = {}
    for e in load_journal():
        st = stacks.setdefault(e['img'], [])
        if e['action'] == 'undo':
            if st:
                st.pop()
        else:
            st.append(e)
    return stacks


def decided_images():
    """Images whose last standing decision resolved the review."""
    return {img for img, st in image_stacks().items()
            if st and (st[-1]['action'] in ('reject', 'finalize')
                       or (st[-1]['action'] == 'approve' and 'blacklisted' in st[-1]))}


def pending_items():
    """Queue entries still awaiting a decision, in queue order."""
    items = json.load(open(QUEUE_PATH)) if QUEUE_PATH.exists() else []
    stacks = image_stacks()

    def pending(it):
        st = stacks.get(it['img'], [])
        dec = [e for e in st if e['action'] in ('approve', 'finalize', 'reject')]
        if not dec:
            return True
        last = dec[-1]
        if last['action'] == 'finalize' or \
                (last['action'] == 'approve' and 'blacklisted' in last):
            return False
        if last['action'] == 'reject':
            rejects = sum(1 for e in dec if e['action'] == 'reject')
            return it.get('manual') and rejects < 2
        return True
    return [it for it in items if pending(it)], items


def rebuild_queue():
    """Build queue.json from the latest gal17577 live-candidate file."""
    kept = json.load(open(TMP / 'gal17577_band3_live.json'))
    rej = load_rejects()
    names = {p['id']: p['name'] for p in
             gql('{ findPerformers(filter:{per_page:-1}) { performers { id name } } }')['data']['findPerformers']['performers']}
    deleted = set(json.load(open(TMP / 'deleted_vectors.json'))) | {'7291', '7344', '7345', '8872', '8915', '8955', '8899'}
    done = decided_images()
    items = []
    for r in kept:
        img = r['img']
        if img in done:
            continue
        cands = [{'pid': p, 'name': names.get(p, '#' + p), 'dist': d}
                 for p, d in r['matches']
                 if p not in deleted and p in names and p not in rej.get(img, [])]
        if cands:
            items.append({'img': img, 'cands': cands})
    items.sort(key=lambda it: it['cands'][0]['dist'])
    json.dump(items, open(QUEUE_PATH, 'w'))
    print(f'{len(items)} items -> {QUEUE_PATH}')


def apply_tag(img, pid):
    cur = gql('query($id:ID!){ findImage(id:$id) { performers { id } } }', {'id': img})
    perf = {p['id'] for p in (cur['data'].get('findImage') or {}).get('performers') or []}
    added = pid not in perf
    perf.add(pid)
    r = gql('mutation($id:ID!,$p:[ID!]!){ imageUpdate(input:{id:$id, performer_ids:$p}) { id } }',
            {'id': img, 'p': sorted(perf)})
    if r.get('errors'):
        raise RuntimeError(str(r['errors']))
    return added


def remove_tag(img, pid):
    cur = gql('query($id:ID!){ findImage(id:$id) { performers { id } } }', {'id': img})
    perf = [p['id'] for p in (cur['data'].get('findImage') or {}).get('performers') or [] if p['id'] != pid]
    r = gql('mutation($id:ID!,$p:[ID!]!){ imageUpdate(input:{id:$id, performer_ids:$p}) { id } }',
            {'id': img, 'p': perf})
    if r.get('errors'):
        raise RuntimeError(str(r['errors']))


def set_studio(img, sid):
    r = gql('mutation($id:ID!,$s:ID){ imageUpdate(input:{id:$id, studio_id:$s}) { id } }',
            {'id': img, 's': sid})
    if r.get('errors'):
        raise RuntimeError(str(r['errors']))


def get_studio(img):
    cur = gql('query($id:ID!){ findImage(id:$id) { studio { id } } }', {'id': img})
    st = (cur['data'].get('findImage') or {}).get('studio') or {}
    return st.get('id')


_names_cache = None
_allperfs_cache = None


def perf_names():
    return {p['id']: p['name'] for p in
            gql('{ findPerformers(filter:{per_page:-1}) { performers { id name } } }')
            ['data']['findPerformers']['performers']}


_pl_cache = {'t': 0, 'rows': []}
def perf_list():
    """[{id, name, count}] every performer, most-used first — 5min ttl cache.
    Powers the tagger panel's Common/All views (Stash graphql can't sort
    performers by image_count, so we sort here)."""
    if time.time() - _pl_cache['t'] > 300 or not _pl_cache['rows']:
        rows = [{'id': str(p['id']), 'name': p['name'], 'count': p.get('image_count') or 0,
                 'aliases': [a for a in (p.get('alias_list') or []) if a]}
                for p in gql('{ findPerformers(filter:{per_page:-1}) { performers { id name image_count alias_list } } }')
                ['data']['findPerformers']['performers']]
        rows.sort(key=lambda r: (-r['count'], r['name'].lower()))
        _pl_cache['rows'] = rows
        _pl_cache['t'] = time.time()
    return _pl_cache['rows']


def recent_performers(limit=None):
    """Performers approved via this tool, most-recently-tagged first."""
    seen = {}
    for e in load_journal():
        if e['action'] == 'approve':
            seen[e['pid']] = e.get('ts', 0)
    names = perf_names()
    ordered = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)
    if limit:
        ordered = ordered[:limit]
    return [{'pid': p, 'name': names[p]} for p, _ in ordered if p in names]


def group_view(min_size=2):
    """Cluster pending queue items by top candidate pid."""
    done = decided_images()
    items = json.load(open(QUEUE_PATH)) if QUEUE_PATH.exists() else []
    groups = {}
    for it in items:
        if it['img'] in done or not it.get('cands'):
            continue
        top = it['cands'][0]
        g = groups.setdefault(str(top['pid']), {'pid': str(top['pid']), 'name': top['name'], 'members': []})
        g['members'].append({'img': it['img'], 'dist': top.get('dist')})
    out = [g for g in groups.values() if len(g['members']) >= min_size]
    out.sort(key=lambda g: (-len(g['members']), min(m.get('dist') or 9 for m in g['members'])))
    return out


def history_stack():
    """Current undo stack (image ids in decision order) + total action count."""
    stack, total = [], 0
    for e in load_journal():
        if e['action'] == 'undo':
            if stack:
                stack.pop()
        else:
            stack.append(e['img'])
            total += 1
    return {'stack': stack, 'total': total}


def _rank_hits(rows, q, limit):
    """Stash's q filter matches names AND aliases but sorts alphabetically — so
    searching 'olga' buries actual Olgas under anyone with an Olga alias. Re-rank
    by match quality: exact name > name-prefix > name-contains > alias matches.
    Returns rows annotated with 'aka' when the best match was an alias, so the
    client can explain why Alice shows up for 'olga'."""
    ql = q.lower()

    def score(r):
        nm = (r.get('name') or '').lower()
        if nm == ql:
            return (0, nm)
        if nm.startswith(ql):
            return (1, nm)
        if ql in nm:
            return (2, nm)
        best = None
        for a in r.get('alias_list') or []:
            al = a.lower()
            if al == ql:
                best = min(best or 9, 3)
                r['aka'] = a
            elif al.startswith(ql):
                if (best or 9) > 4:
                    best = 4
                    r['aka'] = a
            elif ql in al:
                if (best or 9) > 5:
                    best = 5
                    r['aka'] = a
        if best is not None:
            return (best, nm)
        return (6, nm)  # matched some other field — keep but rank last

    rows.sort(key=score)
    return rows[:limit]


def search_both(q):
    perfs = gql('query($q:String!){ findPerformers(filter:{q:$q, per_page:100}) { performers { id name alias_list } } }',
                {'q': q})['data']['findPerformers']['performers']
    perfs = _rank_hits(perfs, q, 12)
    for p in perfs:
        p.pop('alias_list', None)
    studs = gql('query($q:String!){ findStudios(filter:{q:$q, per_page:8}) { studios { id name } } }',
                {'q': q})['data']['findStudios']['studios']
    return {'performers': perfs, 'studios': studs}


# ---------------- bulk tagger ----------------

_tags_cache = None


TAG_BLACKLIST_PATH = BULK_DIR / 'tag_blacklist.txt'
_tag_bl = {'mtime': None, 'ids': set(), 'names': set()}


def tag_blacklist():
    """Tags hidden from the tagger catalog/search (workflow markers, etc.).
    Reloaded when tag_blacklist.txt changes — one name or numeric id per line."""
    try:
        mt = TAG_BLACKLIST_PATH.stat().st_mtime
    except OSError:
        _tag_bl['mtime'] = None
        _tag_bl['ids'], _tag_bl['names'] = set(), set()
        return _tag_bl
    if mt != _tag_bl['mtime']:
        ids, names = set(), set()
        for ln in open(TAG_BLACKLIST_PATH, encoding='utf-8'):
            ln = ln.strip()
            if not ln or ln.startswith('#'):
                continue
            if ln.isdigit():
                ids.add(ln)
            else:
                names.add(ln.lower())
        _tag_bl['mtime'], _tag_bl['ids'], _tag_bl['names'] = mt, ids, names
    return _tag_bl


def all_tags():
    global _tags_cache
    if _tags_cache is None:
        d = gql('{ findTags(filter:{per_page:-1}) { tags { id name image_count parents { id } } } }')
        _tags_cache = {str(t['id']): {'name': t['name'],
                                     'count': t.get('image_count') or 0,
                                     'parents': [str(p['id']) for p in t.get('parents') or []]}
                       for t in d['data']['findTags']['tags']}
    return _tags_cache


_schema_cache = {'mtime': None, 'data': {}}
def tag_schema():
    """BulkTagger/tag_schema.json — gates, views, quick filters, blocked lists.
    mtime-watched like the blacklist: edits apply without a restart."""
    f = BULK_DIR / 'tag_schema.json'
    try:
        mt = f.stat().st_mtime
        if _schema_cache['mtime'] != mt:
            try:
                _schema_cache['data'] = json.loads(f.read_text(encoding='utf-8'))
            except Exception as e:
                print(f'tag_schema: parse failed, keeping last good: {e}')
            _schema_cache['mtime'] = mt
    except OSError:
        if _schema_cache['data']:
            _schema_cache.update(mtime=None, data={})
    return _schema_cache['data']


def blocked_tags():
    """Merged blocklist: legacy tag_blacklist.txt + schema blocked/blocked_subtrees."""
    bl = tag_blacklist()
    ids, names = set(bl['ids']), set(bl['names'])
    sc = tag_schema()
    for x in sc.get('blocked') or []:
        if isinstance(x, int) or (isinstance(x, str) and x.strip().isdigit()): ids.add(str(x).strip())
        else: names.add(str(x).strip().lower())
    # blocked_subtrees: a tag is blocked if it's a member of, or descends from,
    # any named root — resolves through the hierarchy so children block too.
    # `seen` tracks traversal separately from `ids` — a node already blocked by
    # another means still gets its children visited.
    at = all_tags()
    kids = {}
    for tid, t in at.items():
        for p in t['parents']: kids.setdefault(p, set()).add(tid)
    for root in sc.get('blocked_subtrees') or []:
        rid = next((k for k, t in at.items() if t['name'].lower() == str(root).strip().lower()), str(root).strip())
        stack, seen = [rid], set()
        while stack:
            cur = stack.pop()
            if cur in seen: continue
            seen.add(cur)
            ids.add(cur)
            stack.extend(kids.get(cur, ()))
    return ids, names


def tag_with_parents(tids):
    at = all_tags()
    out, stack = set(), [str(t) for t in tids]
    while stack:
        t = stack.pop()
        if t in out:
            continue
        out.add(t)
        stack.extend(at.get(t, {}).get('parents', []))
    return out


IMG_FIELDS = ('id rating100 files { basename path width height } '
              'studio { id name } performers { id name } tags { id } '
              'galleries { id title performers { id name } }')


_ptag_cache = {'t': 0, 'map': {}}
def perf_tags(pids):
    """{pid: [tid]} — performer tag memberships, 60s TTL cache (they change rarely,
    and a streaming pool fetch calls this per page)."""
    global _ptag_cache
    now = time.time()
    if now - _ptag_cache['t'] > 60:
        _ptag_cache = {'t': now, 'map': {}}
    pids = [str(p) for p in pids]
    miss = [p for p in pids if p not in _ptag_cache['map']]
    if miss:
        d = gql('query($ids:[Int!]){ findPerformers(performer_ids:$ids, filter:{per_page:-1}) '
                '{ performers { id tags { id } } } }', {'ids': [int(p) for p in miss]})
        for p in (((d or {}).get('data') or {}).get('findPerformers') or {}).get('performers') or []:
            _ptag_cache['map'][str(p['id'])] = [str(t['id']) for t in p.get('tags') or []]
        for p in miss:
            _ptag_cache['map'].setdefault(p, [])
    return {p: _ptag_cache['map'].get(p, []) for p in pids}


_pdet_cache = {'t': 0, 'map': {}}
def perf_detail(pids):
    """{pid: {name, birthdate, ethnicity, ...}} — profile cards for tooltips,
    5min TTL cache."""
    now = time.time()
    if now - _pdet_cache['t'] > 300:
        _pdet_cache['t'] = now
    pids = [str(p) for p in pids]
    miss = [p for p in pids if p not in _pdet_cache['map']]
    if miss:
        d = gql('query($ids:[Int!]){ findPerformers(performer_ids:$ids, filter:{per_page:-1}) '
                '{ performers { id name gender birthdate ethnicity hair_color measurements '
                'fake_tits image_count details tags { id name } } } }', {'ids': [int(p) for p in miss]})
        for p in (((d or {}).get('data') or {}).get('findPerformers') or {}).get('performers') or []:
            _pdet_cache['map'][str(p['id'])] = {
                'name': p.get('name'), 'gender': p.get('gender'),
                'birthdate': p.get('birthdate'), 'ethnicity': p.get('ethnicity'),
                'hair_color': p.get('hair_color'), 'measurements': p.get('measurements'),
                'fake_tits': p.get('fake_tits'), 'image_count': p.get('image_count'),
                'details': (p.get('details') or '')[:300],
                'tags': [t['name'] for t in p.get('tags') or []],
            }
        for p in miss:
            _pdet_cache['map'].setdefault(p, None)
    return {p: _pdet_cache['map'].get(p) for p in pids if _pdet_cache['map'].get(p)}


def _pool_item(im, enrich=None):
    f0 = (im.get('files') or [{}])[0]
    path = f0.get('path') or ''
    if not path:
        return None  # file-less record (e.g. zip-only entry) — nothing to show or tag
    it = {
        'img': str(im['id']),
        'file': os.path.basename(path),
        'dir': os.path.dirname(path),
        'w': f0.get('width'), 'h': f0.get('height'),
        'studio': im.get('studio'),
        'perfs': [{'pid': str(p['id']), 'name': p['name']} for p in im.get('performers') or []],
        'tids': [str(t['id']) for t in im.get('tags') or []],
        'rating': im.get('rating100'),
        'gals': [{'id': str(g['id']), 'title': g.get('title') or ''} for g in im.get('galleries') or []],
    }
    if enrich:
        iid = str(im['id'])
        s = (enrich.get('subj') or {}).get(iid)
        if s:
            it['subj'] = s.get('a')          # largest person box / frame
            it['subjAll'] = s.get('s')       # all person boxes / frame
            it['np'] = s.get('n')            # detected people count
            it['blur'] = s.get('blur')       # laplacian variance (higher = sharper)
        f = (enrich.get('face') or {}).get(iid)
        if isinstance(f, dict):
            frame = (f.get('w') or 0) * (f.get('h') or 0)
            best = max(((b[1] - b[3]) * (b[2] - b[0]) for b in f.get('b') or []), default=0)
            if frame:
                it['farea'] = round(best / frame, 3)
            it['nf'] = len(f.get('b') or [])
        g = (enrich.get('gender') or {}).get(iid)
        if g:
            it['gnd'] = g                   # per-face gender counts {'m','f','u'}
        pr = (enrich.get('pred') or {}).get(iid)
        if pr:
            it['pred'] = pr                  # {axis: tag, 'multi': [tags]} CLIP winners
        pt = enrich.get('ptags') or {}
        union = sorted({t for p in it['perfs'] for t in pt.get(p['pid'], [])}, key=int)
        if union:
            it['ptags'] = union              # virtual: tags inherited from performers
        seen = {p['pid'] for p in it['perfs']}
        gperfs = {}
        for g in im.get('galleries') or []:
            for p in g.get('performers') or []:
                pid = str(p['id'])
                if pid not in seen and pid not in gperfs:
                    gperfs[pid] = {'pid': pid, 'name': p['name']}  # via gallery
        if gperfs:
            it['gperfs'] = sorted(gperfs.values(), key=lambda p: p['name'])
        fm = (enrich.get('fmatch') or {}).get(iid)
        if fm and fm['pid'] not in seen and fm['pid'] not in gperfs:
            it['fsug'] = fm                   # face-match suggestion, unassigned
    return it


def _pool_spec(spec):
    img_filter = {}
    gals = spec.get('galleries') or ([spec['gallery']] if spec.get('gallery') else [])
    if gals:
        img_filter['galleries'] = {'value': [str(g) for g in gals], 'modifier': 'INCLUDES'}
    if spec.get('performer'):
        img_filter['performers'] = {'value': [str(spec['performer'])], 'modifier': 'INCLUDES'}
    if spec.get('tag'):
        img_filter['tags'] = {'value': [str(spec['tag'])], 'modifier': 'INCLUDES_ALL'}
    if spec.get('missing_tag'):
        img_filter['tags'] = {'value': [str(spec['missing_tag'])], 'modifier': 'EXCLUDES'}
    if spec.get('missing_perf'):
        img_filter['performers'] = {'modifier': 'IS_NULL'}
    if spec.get('missing_studio'):
        img_filter['studios'] = {'modifier': 'IS_NULL'}
    ids = None
    if spec.get('queue'):
        items, _ = pending_items()
        ids = [int(it['img']) for it in items if str(it['img']).isdigit()]
    elif spec.get('ids'):
        ids = [int(i) for i in spec['ids'] if str(i).isdigit()]
    cap = 50000 if spec.get('all') else min(int(spec.get('limit') or 500), 50000)
    return img_filter, ids, cap


def bulk_pool(spec):
    img_filter, ids, cap = _pool_spec(spec)
    if ids is not None:
        d = gql('query($ids:[Int!]){ findImages(image_ids:$ids, filter:{per_page:-1}) '
                '{ count images { %s } } }' % IMG_FIELDS, {'ids': ids[:cap]})
    else:
        d = gql('query($f:ImageFilterType!,$q:String,$pp:Int){ findImages(image_filter:$f, '
                'filter:{per_page:$pp, q:$q}) { count images { %s } } }' % IMG_FIELDS,
                {'f': img_filter, 'q': spec.get('q') or None, 'pp': cap})
    ims = d['data'].get('findImages') or {}
    enrich = {'subj': _load_json(SUBJ_PATH, {}), 'face': _load_json(FMETA_PATH, {}), 'gender': _load_json(GENDER_PATH, {})}
    images = ims.get('images') or []
    enrich['pred'] = clip_preds([im['id'] for im in images])
    enrich['fmatch'] = face_matches_for([im['id'] for im in images])
    enrich['ptags'] = perf_tags({p['id'] for im in images for p in im.get('performers') or []})
    return {'total': ims.get('count') or 0,
            'items': [it for it in (_pool_item(im, enrich) for im in images) if it]}


POOL_PAGE = 800


def bulk_pool_stream(wfile, spec):
    """ndjson: {'total':N} then {'items':[...]} per page — client appends as it
      reads so the grid fills progressively instead of blocking on one huge
      GraphQL query"""
    def wr(obj):
        wfile.write((json.dumps(obj, separators=(',', ':')) + '\n').encode())
        wfile.flush()
    img_filter, ids, cap = _pool_spec(spec)
    enrich = {'subj': _load_json(SUBJ_PATH, {}), 'face': _load_json(FMETA_PATH, {}), 'gender': _load_json(GENDER_PATH, {})}
    try:
        if ids is not None:
            wr({'total': len(ids)})
            truncated = len(ids) > cap
            for i in range(0, min(len(ids), cap), POOL_PAGE):
                chunk = ids[i:i + POOL_PAGE]
                d = gql('query($ids:[Int!]){ findImages(image_ids:$ids, filter:{per_page:-1}) '
                        '{ images { %s } } }' % IMG_FIELDS, {'ids': chunk})
                ims = ((d or {}).get('data') or {}).get('findImages') or {}
                page_ims = ims.get('images') or []
                enrich['pred'] = clip_preds([im['id'] for im in page_ims])
                enrich['fmatch'] = face_matches_for([im['id'] for im in page_ims])
                enrich['ptags'] = perf_tags({p['id'] for im in page_ims for p in im.get('performers') or []})
                wr({'items': [it for it in (_pool_item(im, enrich) for im in page_ims) if it]})
            wr({'truncated': truncated})
        else:
            page = 0
            sent = 0
            total = None
            while sent < cap:
                page += 1
                d = gql('query($f:ImageFilterType!,$q:String,$pp:Int,$pg:Int){ findImages(image_filter:$f, '
                        'filter:{per_page:$pp, page:$pg, q:$q}) { count images { %s } } }' % IMG_FIELDS,
                        {'f': img_filter, 'q': spec.get('q') or None, 'pp': POOL_PAGE, 'pg': page})
                ims = ((d or {}).get('data') or {}).get('findImages') or {}
                if total is None:
                    total = ims.get('count') or 0
                    wr({'total': total})
                batch = ims.get('images') or []
                if not batch:
                    break
                enrich['pred'] = clip_preds([im['id'] for im in batch])
                enrich['fmatch'] = face_matches_for([im['id'] for im in batch])
                enrich['ptags'] = perf_tags({p['id'] for im in batch for p in im.get('performers') or []})
                items = [it for it in (_pool_item(im, enrich) for im in batch) if it][:cap - sent]
                wr({'items': items})
                sent += len(items)
                if len(batch) < POOL_PAGE:
                    break
            wr({'truncated': sent >= cap and (total or 0) > sent})
    except Exception as e:
        try:
            wr({'err': str(e)})
        except Exception:
            pass


def bulk_apply(body):
    imgs = [str(i) for i in body.get('imgs', [])]
    if not imgs:
        return {'ok': False, 'err': 'no images'}
    # virtual parents — write only the explicitly chosen tags; ancestors are
    # inferred for display/filtering, not stored
    add_t = {str(t) for t in body.get('add_tags') or []}
    rem_t = {str(t) for t in body.get('rem_tags') or []}
    add_p = {str(p) for p in body.get('add_perfs') or []}
    rem_p = {str(p) for p in body.get('rem_perfs') or []}
    has_stu = 'studio' in body
    sid = str(body['studio']) if body.get('studio') else None
    rating = body.get('rating')
    if not (add_t or rem_t or add_p or rem_p or has_stu or rating is not None):
        return {'ok': True, 'done': 0, 'errs': []}
    # snapshot current state for the journal + missing-image detection
    d = gql('query($ids:[Int!]){ findImages(image_ids:$ids, filter:{per_page:-1}) '
            '{ images { id tags { id } performers { id } studio { id } rating100 } } }',
            {'ids': [int(i) for i in imgs]})
    cur = {str(im['id']): im for im in (((d or {}).get('data') or {}).get('findImages') or {}).get('images') or []}
    found = [i for i in imgs if i in cur]
    missing = [i for i in imgs if i not in cur]
    if not found:
        return {'ok': True, 'done': 0, 'errs': missing[:10]}
    # atomic bulk update — ADD/REMOVE modes, no read-modify-write race
    calls = []
    op = {}
    if add_t:
        op['tag_ids'] = {'mode': 'ADD', 'ids': [int(t) for t in add_t]}
    if add_p:
        op['performer_ids'] = {'mode': 'ADD', 'ids': [int(p) for p in add_p]}
    if op:
        calls.append(op)
    op = {}
    if rem_t:
        op['tag_ids'] = {'mode': 'REMOVE', 'ids': [int(t) for t in rem_t]}
    if rem_p:
        op['performer_ids'] = {'mode': 'REMOVE', 'ids': [int(p) for p in rem_p]}
    if op:
        calls.append(op)
    op = {}
    if has_stu:
        op['studio_id'] = int(sid) if sid else None
    if rating is not None:
        op['rating100'] = int(rating) if int(rating) else None
    if op:
        calls.append(op)
    updated = set()
    try:
        for op in calls:
            r = gql('mutation($in:BulkImageUpdateInput!){ bulkImageUpdate(input:$in) { id } }',
                    {'in': {'ids': [int(i) for i in found], **op}})
            if r.get('errors'):
                return {'ok': False, 'err': r['errors'][0].get('message', 'mutation failed'),
                        'done': len(updated), 'errs': [i for i in imgs if i not in updated][:10]}
            updated |= {str(im['id']) for im in (r['data'].get('bulkImageUpdate') or [])}
    except Exception as e:
        return {'ok': False, 'err': str(e), 'done': len(updated),
                'errs': [i for i in imgs if i not in updated][:10]}
    # no mutation errors → every found image was processed; images absent from
    # 'updated' were no-ops (already in the target state), not failures
    for i in found:
        im = cur[i]
        journal({'action': 'bulk', 'img': i,
                 'add_tags': sorted(add_t, key=int), 'rem_tags': sorted(rem_t, key=int),
                 'add_perfs': sorted(add_p, key=int), 'rem_perfs': sorted(rem_p, key=int),
                 'sid': sid if has_stu else None, 'rating': rating,
                 'old_tids': [str(t['id']) for t in im.get('tags') or []],
                 'old_pids': [str(p['id']) for p in im.get('performers') or []],
                 'old_sid': (im.get('studio') or {}).get('id'),
                 'old_rating': im.get('rating100')})
    return {'ok': True, 'done': len(found), 'errs': missing[:10]}


def bulk_search(q):
    r = search_both(q)
    tags = gql('query($q:String!){ findTags(filter:{q:$q, per_page:15}) { tags { id name } } }',
               {'q': q})['data']['findTags']['tags']
    ids, names = blocked_tags()
    r['tags'] = [t for t in tags
                 if str(t['id']) not in ids and t['name'].lower() not in names]
    return r


def gallery_search(q):
    d = gql('query($q:String!){ findGalleries(filter:{q:$q, per_page:15}) '
            '{ galleries { id title folder { path } } } }', {'q': q})
    out = []
    for g in d['data']['findGalleries']['galleries']:
        gpath = (g.get('folder') or {}).get('path') or ''
        g['label'] = g.get('title') or os.path.basename(gpath.rstrip('/\\')) \
            or gpath or ('#' + str(g['id']))
        out.append(g)
    return {'galleries': out}


# ---------- bulk scan jobs (phash / face vectors) ----------

PHASH_PATH = BULK_DIR / 'phash.json'
FVEC_PATH = BULK_DIR / 'face_vecs.json'
CVEC_PATH = BULK_DIR / 'clip_vecs.json'
CTEXT_PATH = BULK_DIR / 'clip_text.json'
SUBJ_PATH = BULK_DIR / 'subject_vecs.json'
GENDER_PATH = BULK_DIR / 'face_gender.json'
FMETA_PATH = BULK_DIR / 'face_meta.json'
CPRED_PATH = BULK_DIR / 'clip_pred.json'

# CLIP zero-shot label set mapped to the real tag tree.
# 'exclusive' categories are mutually-exclusive axes → argmax + margin.
# 'multi' categories are independent tags → per-tag absolute threshold.
CLIP_CATS = {
    'hair_color': 'exclusive', 'hair_length': 'exclusive', 'ethnicity': 'exclusive',
    'skin': 'exclusive', 'tits': 'exclusive', 'tits_type': 'exclusive',
    'framing': 'exclusive', 'composition': 'exclusive', 'body': 'exclusive',
    'age': 'exclusive', 'pussy': 'exclusive', 'pubic': 'exclusive',
    'pose': 'exclusive', 'angle': 'exclusive', 'style': 'exclusive',
    'lighting': 'exclusive',
    'attire': 'multi', 'act': 'multi', 'feature': 'multi', 'setting': 'multi',
}
CLIP_LABELS = [
    # --- exclusive axes ---
    ('hair_color', 'Blonde Hair (Female)', 'a photo of a blonde woman'),
    ('hair_color', 'Platinum Blond Hair', 'a photo of a platinum blonde woman'),
    ('hair_color', 'Brown Hair (Female)', 'a photo of a brunette woman'),
    ('hair_color', 'Black Hair (Female)', 'a photo of a woman with black hair'),
    ('hair_color', 'Red Hair (Female)', 'a photo of a redhead woman'),
    ('hair_color', 'Colored Hair (Female)', 'a photo of a woman with brightly dyed hair'),
    ('hair_length', 'Short Hair (Female)', 'a photo of a woman with short hair'),
    ('hair_length', 'Medium Hair (Female)', 'a photo of a woman with shoulder-length hair'),
    ('hair_length', 'Long Hair (Female)', 'a photo of a woman with long hair'),
    ('ethnicity', 'White Woman', 'a photo of a white woman'),
    ('ethnicity', 'Asian Woman', 'a photo of an asian woman'),
    ('ethnicity', 'Black Woman', 'a photo of a black woman'),
    ('ethnicity', 'Latina Woman', 'a photo of a latina woman'),
    ('skin', 'Pale Skin', 'a photo of a pale-skinned woman'),
    ('skin', 'Medium Skin', 'a photo of a woman with medium skin tone'),
    ('skin', 'Tanned Skin', 'a photo of a tanned woman'),
    ('skin', 'Brown Skin', 'a photo of a brown-skinned woman'),
    ('skin', 'Dark Skin', 'a photo of a dark-skinned black woman'),
    ('tits', 'Small Tits', 'a photo of a woman with small breasts'),
    ('tits', 'Medium Tits', 'a photo of a woman with medium breasts'),
    ('tits', 'Big Tits', 'a photo of a woman with large breasts'),
    ('tits', 'Huge Tits', 'a photo of a woman with huge breasts'),
    ('tits_type', 'Natural Tits', 'a photo of a woman with natural breasts'),
    ('tits_type', 'Fake Tits', 'a photo of a woman with breast implants'),
    ('framing', 'Extreme Close Up', 'an extreme close-up photo, one detail fills the whole frame'),
    ('framing', 'Close Up', 'a close-up photo'),
    ('framing', 'Portrait Shot', 'a portrait photo of a woman, head and shoulders'),
    ('framing', 'Medium Shot', 'a medium shot photo of a woman, waist up'),
    ('framing', 'Full Body', 'a full body photo of a woman, head to toe'),
    ('framing', 'Wide Shot', 'a wide shot photo, full body visible'),
    ('composition', 'Solo Female', 'a photo of a single woman alone'),
    ('composition', 'Twosome (Straight)', 'a photo of a man and a woman having sex'),
    ('composition', 'Threesome (BGG)', 'a photo of a man with two women'),
    ('composition', 'Lesbian Action', 'a photo of two women together'),
    ('composition', 'Group Sex', 'a photo of a group of people having sex'),
    ('body', 'Slim', 'a photo of a slim woman'),
    ('body', 'Average Body', 'a photo of a woman with an average body'),
    ('body', 'Thick', 'a photo of a thick, curvy woman'),
    ('body', 'Chubby', 'a photo of a chubby woman'),
    ('body', 'BBW', 'a photo of a very overweight woman'),
    ('body', 'Bimbo', 'a photo of a bimbo woman with exaggerated features'),
    ('age', 'Teen Girl (18–22)', 'a photo of a young woman, late teens'),
    ('age', 'MILF (30-50)', 'a photo of a middle-aged woman'),
    ('age', 'MILF (50-70)', 'a photo of an older mature woman'),
    ('pussy', 'Innie Pussy', 'a photo of a vulva with concealed labia'),
    ('pussy', 'Outie Pussy', 'a photo of a vulva with protruding labia'),
    ('pose', 'Standing', 'a photo of a woman standing upright'),
    ('pose', 'Sitting', 'a photo of a woman sitting down'),
    ('pose', 'Kneeling Down', 'a photo of a woman kneeling'),
    ('pose', 'Lying on Back', 'a photo of a woman lying on her back'),
    ('pose', 'Lying on Front', 'a photo of a woman lying on her stomach'),
    ('pose', 'Bent Over', 'a photo of a woman bent over at the waist'),
    ('pose', 'On All Fours', 'a photo of a woman on hands and knees, all fours'),
    ('pose', 'Squatting', 'a photo of a woman squatting'),
    ('pose', 'Legs Up', 'a photo of a woman lying with her legs raised up'),
    ('angle', 'POV', 'a POV photo, point of view shot'),
    ('angle', 'From Above', 'a photo taken from above, high angle looking down'),
    ('angle', 'From Below', 'a photo taken from below, low angle looking up'),
    ('angle', 'Side View', 'a photo of a woman in side profile view'),
    ('angle', 'Mirror Selfie', 'a mirror selfie photo'),
    ('angle', 'Selfie', 'a selfie photo taken by the woman herself'),
    ('angle', 'View from Behind', 'a photo of a woman viewed from behind'),
    ('style', 'Professional Photo', 'a professional studio photograph, polished'),
    ('style', 'Amateur', 'an amateur homemade photo'),
    ('style', 'Candid', 'a candid unposed photo'),
    ('style', 'Screenshot', 'a screenshot or video still frame'),
    ('lighting', 'Studio Lighting', 'a photo with professional studio lighting'),
    ('lighting', 'Natural Light', 'a photo lit by natural daylight'),
    ('lighting', 'Low Light', 'a dark moody low-light photo'),
    ('lighting', 'Flash Photo', 'a photo taken with harsh direct camera flash'),
    ('pubic', 'Hairy Pussy', 'a photo of a woman with pubic hair'),
    ('pubic', 'Hairless Genitals (Female)', 'a photo of a woman with shaved pubic area'),
    # --- attire (multi) ---
    ('attire', 'Bikini', 'a photo of a woman in a bikini'),
    ('attire', 'Slingkini', 'a photo of a woman in a slingshot bikini'),
    ('attire', 'Lingerie', 'a photo of a woman wearing lingerie'),
    ('attire', 'Garter Belt', 'a photo of a woman wearing a garter belt'),
    ('attire', 'Slutwear', 'a photo of a woman in revealing clubwear'),
    ('attire', 'Dress', 'a photo of a woman wearing a dress'),
    ('attire', 'Sundress', 'a photo of a woman wearing a sundress'),
    ('attire', 'Mini Skirt', 'a photo of a woman wearing a mini skirt'),
    ('attire', 'Thong', 'a photo of a woman wearing a thong'),
    ('attire', 'Underwear', 'a photo of a woman in underwear'),
    ('attire', 'One-piece', 'a photo of a woman in a one-piece swimsuit'),
    ('attire', 'Stockings', 'a photo of a woman wearing stockings'),
    ('attire', 'Black Stockings', 'a photo of a woman wearing black stockings'),
    ('attire', 'White Stockings', 'a photo of a woman wearing white stockings'),
    ('attire', 'Fishnet Stockings', 'a photo of a woman wearing fishnet stockings'),
    ('attire', 'Pantyhose', 'a photo of a woman wearing pantyhose'),
    ('attire', 'High Heels', 'a photo of a woman wearing high heels'),
    ('attire', 'Platform Heels', 'a photo of a woman wearing platform heels'),
    ('attire', 'Wedge Heels', 'a photo of a woman wearing wedge heel shoes'),
    ('attire', 'Platform Boots', 'a photo of a woman wearing platform boots'),
    ('attire', 'Latex', 'a photo of a woman wearing latex clothing'),
    ('attire', 'Leather', 'a photo of a woman wearing leather clothing'),
    ('attire', 'Cop', 'a photo of a woman in a police costume'),
    ('attire', 'Nurse', 'a photo of a woman in a nurse costume'),
    ('attire', 'Stewardess', 'a photo of a woman in a flight attendant uniform'),
    ('attire', 'Schoolgirl Outfit', 'a photo of a woman in a schoolgirl outfit'),
    ('attire', 'Maid Outfit', 'a photo of a woman in a maid outfit'),
    ('attire', 'Bra and Panties', 'a photo of a woman in bra and panties'),
    ('attire', 'Non-nude', 'a photo of a fully clothed woman'),
    ('attire', 'Topless Only', 'a photo of a topless woman'),
    # --- acts (multi) ---
    ('act', 'Blowjob', 'a photo of oral sex, fellatio'),
    ('act', 'Vaginal Sex', 'a photo of vaginal sex, penetration'),
    ('act', 'Anal Sex', 'a photo of anal sex'),
    ('act', 'Oral Sex', 'a photo of oral sex'),
    ('act', 'Pussy Licking', 'a photo of cunnilingus'),
    ('act', 'Kissing', 'a photo of two people kissing'),
    ('act', 'Female Masturbation', 'a photo of a woman masturbating'),
    ('act', 'Fingering', 'a photo of fingering'),
    ('act', 'Vaginal Dildo', 'a photo of a dildo inserted vaginally'),
    ('act', 'Anal Dildo', 'a photo of a dildo inserted anally'),
    ('act', 'Dildo Sucking', 'a photo of a woman sucking a dildo'),
    ('act', 'Toys', 'a photo of a woman using a sex toy'),
    ('act', 'Scissoring', 'a photo of two women scissoring'),
    ('act', 'Missionary', 'a photo of sex in missionary position'),
    ('act', 'Doggy Style', 'a photo of sex from behind, doggy style'),
    ('act', 'Cowgirl', 'a photo of a woman on top during sex'),
    ('act', 'Titty Fuck', 'a photo of titty fucking, breasts around penis'),
    ('act', 'Spread Legs', 'a photo of a woman with spread legs'),
    ('act', 'Spread Pussy', 'a photo of a woman spreading her labia'),
    ('act', 'Spread Ass', 'a photo of a woman spreading her buttocks'),
    ('act', 'Anal Gape', 'a photo of an anal gape'),
    ('act', 'Striptease', 'a photo of a woman undressing, striptease'),
    ('act', 'Facesitting', 'a photo of facesitting'),
    # --- features (multi) ---
    ('feature', 'Tattoos', 'a photo of a tattooed woman'),
    ('feature', 'Heavily Tattooed', 'a photo of a heavily tattooed woman'),
    ('feature', 'Freckles', 'a photo of a woman with freckles'),
    ('feature', 'Pregnant', 'a photo of a pregnant woman'),
    ('feature', 'Bangs (Hairstyle)', 'a photo of a woman with bangs, fringe hairstyle'),
    ('feature', 'Wavy Hair', 'a photo of a woman with wavy hair'),
    ('feature', 'Curly Hair', 'a photo of a woman with curly hair'),
    ('feature', 'Hair Updo', 'a photo of a woman with her hair up'),
    ('feature', 'Ponytail', 'a photo of a woman with a ponytail'),
    ('feature', 'Oil', 'a photo of a woman covered in oil'),
    ('feature', 'Wet Look', 'a photo of a wet woman, wet skin'),
    ('feature', 'Glasses', 'a photo of a woman wearing glasses'),
    ('feature', 'Tongue Out', 'a photo of a woman with her tongue out'),
    ('feature', 'Camel Toe', 'a photo of a camel toe'),
    ('feature', 'Nice Ass', 'a photo of a woman with an attractive butt'),
    # --- setting (multi) ---
    ('setting', 'Outdoors', 'an outdoor photo'),
    ('setting', 'Indoors', 'an indoor photo'),
    ('setting', 'Bedroom', 'a photo taken in a bedroom'),
    ('setting', 'Beach', 'a photo taken at the beach'),
    ('setting', 'Poolside', 'a photo taken by a swimming pool'),
    ('setting', 'Shower', 'a photo taken in a shower'),
    ('setting', 'Bathroom', 'a photo taken in a bathroom'),
    ('setting', 'Kitchen', 'a photo taken in a kitchen'),
    ('setting', 'Office', 'a photo taken in an office'),
]
JOB = {'name': '', 'done': 0, 'total': 0, 'running': False, 'err': '', 'hb': 0, 'cancel': False, 'cancelled': False}
FACE_NPZ = Path(r'M:\Apps\stash\config\plugins\community\star_identifier\star-identifier-encodings\star-identifier-encodings.npz')


def _load_json(p, default):
    try:
        return json.load(open(p, encoding='utf-8'))
    except Exception:
        return default


def _save_json(p, data):
    """Atomic json write — tmp file + os.replace. the caches are rewritten in
    full at every checkpoint; a plain open('w') truncation means any kill or
    crash mid-write destroys the entire cache (observed in production)."""
    import os as _os
    tmp = str(p) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    _os.replace(tmp, p)


def _phash_one(img_id):
    try:
        data = urllib.request.urlopen(f'{STASH}/image/{img_id}/thumbnail', timeout=30).read()
        from PIL import Image
        import imagehash
        return img_id, str(imagehash.phash(Image.open(io.BytesIO(data))))
    except Exception:
        return img_id, None


def _face_one(img_id):
    try:
        data = urllib.request.urlopen(f'{STASH}/image/{img_id}/image', timeout=90).read()
        import face_recognition
        pic = face_recognition.load_image_file(io.BytesIO(data))
        # detection runs once — locations feed the encodings and are cached as
        # a subject-extent signal (face area / frame area)
        boxes = face_recognition.face_locations(pic)
        encs = face_recognition.face_encodings(pic, known_face_locations=boxes)
        h, w = pic.shape[:2]
        return img_id, [list(map(float, e)) for e in encs], \
            {'b': [list(map(int, b)) for b in boxes], 'w': int(w), 'h': int(h)}
    except Exception:
        return img_id, [], None


_CLIP_MODEL = None


def _clip_chunk(ids):
    """Worker: embed a chunk of thumbnails with CLIP ViT-B-32 (one model load per process)."""
    global _CLIP_MODEL
    out = {}
    try:
        if _CLIP_MODEL is None:
            import torch, open_clip
            model, _, prep = open_clip.create_model_and_transforms(
                'ViT-B-32', pretrained='laion2b_s34b_b79k')
            model.eval()
            try:
                import torch_directml
                if torch_directml.is_available():
                    model = model.to(torch_directml.device())
            except Exception:
                pass
            _CLIP_MODEL = (torch, model, prep)
        torch, model, prep = _CLIP_MODEL
        dev = next(model.parameters()).device
        from PIL import Image
        ims, keys = [], []
        for i in ids:
            try:
                data = urllib.request.urlopen(f'{STASH}/image/{i}/thumbnail', timeout=30).read()
                ims.append(prep(Image.open(io.BytesIO(data)).convert('RGB')))
                keys.append(i)
            except Exception:
                out[i] = []
        if ims:
            batch = torch.stack(ims).to(dev)
            with torch.no_grad():
                v = model.encode_image(batch)
                v = v / v.norm(dim=-1, keepdim=True)
            for k, row in zip(keys, v.cpu().tolist()):
                out[k] = row
    except Exception:
        for i in ids:
            out.setdefault(i, [])
    return out


def _gender_chunk(ids):
    """Worker: per-face gender via CLIP on thumbnail crops. Boxes come from
    face_meta (original-image coords, face_recognition order: top/right/bottom/left),
    scaled to the thumbnail. Returns {img: {'m':,'f':,'u':}} — u = ambiguous."""
    global _CLIP_MODEL
    out = {}
    try:
        if _CLIP_MODEL is None:
            import torch, open_clip
            model, _, prep = open_clip.create_model_and_transforms(
                'ViT-B-32', pretrained='laion2b_s34b_b79k')
            model.eval()
            try:
                import torch_directml
                if torch_directml.is_available():
                    model = model.to(torch_directml.device())
            except Exception:
                pass
            tok = open_clip.get_tokenizer('ViT-B-32')
            with torch.no_grad():
                tv = model.encode_text(tok(['a photo of a man', 'a photo of a woman']).to(next(model.parameters()).device))
                tv = tv / tv.norm(dim=-1, keepdim=True)
            _CLIP_MODEL = (torch, model, prep, tv[0].cpu().numpy(), tv[1].cpu().numpy())
        torch, model, prep, tvm, tvf = _CLIP_MODEL
        dev = next(model.parameters()).device
        from PIL import Image
        import numpy as np
        fmeta = _load_json(FMETA_PATH, {})
        for i in ids:
            meta = fmeta.get(str(i)) or {}
            boxes = meta.get('b') or []
            if not boxes or not meta.get('w'):
                continue  # nothing to classify — not cached, so a future face scan can fill it
            try:
                data = urllib.request.urlopen(f'{STASH}/image/{i}/thumbnail', timeout=30).read()
                im = Image.open(io.BytesIO(data)).convert('RGB')
            except Exception:
                continue
            tw, th = im.size
            sx, sy = tw / meta['w'], th / meta['h']
            crops = []
            for (t, r, b, l) in boxes[:12]:
                x0, y0, x1, y1 = int(l * sx), int(t * sy), int(r * sx), int(b * sy)
                w, h = x1 - x0, y1 - y0
                if w < 8 or h < 8:
                    continue
                px, py = int(w * 0.25), int(h * 0.25)
                crops.append(im.crop((max(0, x0 - px), max(0, y0 - py),
                                      min(tw, x1 + px), min(th, y1 + py))))
            if not crops:
                continue
            batch = torch.stack([prep(c) for c in crops]).to(dev)
            with torch.no_grad():
                v = model.encode_image(batch)
                v = v / v.norm(dim=-1, keepdim=True)
            m = f = u = 0
            for row in v.cpu().numpy():
                sm, sf = float(row @ tvm), float(row @ tvf)
                if abs(sm - sf) < 0.03:
                    u += 1
                elif sm > sf:
                    m += 1
                else:
                    f += 1
            out[str(i)] = {'m': m, 'f': f, 'u': u}
    except Exception:
        pass
    return out



_SUBJ_MODEL = None


def _subj_chunk(ids):
    """Worker: per image — person-box extent (largest 'person' box / frame),
    people count, and a blur score (Laplacian variance) from one decode."""
    global _SUBJ_MODEL
    out = {}
    try:
        if _SUBJ_MODEL is None:
            import torch
            from torchvision.models.detection import (
                ssdlite320_mobilenet_v3_large, SSDLite320_MobileNet_V3_Large_Weights)
            w = SSDLite320_MobileNet_V3_Large_Weights.DEFAULT
            m = ssdlite320_mobilenet_v3_large(weights=w)
            m.eval()
            _SUBJ_MODEL = (torch, m, w.transforms())
        torch, m, prep = _SUBJ_MODEL
        import cv2
        import numpy as np
        from PIL import Image
        with torch.no_grad():
            for i in ids:
                try:
                    data = urllib.request.urlopen(
                        f'{STASH}/image/{i}/thumbnail', timeout=30).read()
                    rgb = Image.open(io.BytesIO(data)).convert('RGB')
                    w0, h0 = rgb.size
                    pred = m([prep(rgb)])[0]
                    persons = [(b, s) for b, s, l in zip(
                        pred['boxes'], pred['scores'], pred['labels'])
                        if int(l) == 1 and float(s) >= 0.5]
                    areas = [max(0.0, float(b[2] - b[0]) * float(b[3] - b[1]))
                             for b, _ in persons]
                    gray = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2GRAY)
                    out[str(i)] = {
                        'a': round(min(1.0, max(areas, default=0.0) / (w0 * h0)), 3),
                        's': round(min(1.0, sum(areas) / (w0 * h0)), 3),
                        'n': len(persons),
                        'box': [round(float(x), 1) for x in persons[areas.index(max(areas))][0]]
                               if persons else None,
                        'blur': round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1),
                    }
                except Exception:
                    pass
    except Exception:
        pass
    return out


def run_scan(kind, imgs):
    """Background: compute phash/face/clip vectors for uncached imgs."""
    path = {'phash': PHASH_PATH, 'face': FVEC_PATH, 'clip': CVEC_PATH, 'subject': SUBJ_PATH, 'gender': GENDER_PATH}[kind]
    cache = _load_json(path, {})
    fmeta = _load_json(FMETA_PATH, {}) if kind == 'face' else None
    todo = [str(i) for i in imgs if str(i) not in cache]
    JOB.update(name=kind, total=len(todo), done=0, running=True, err='', hb=time.time(), cancel=False, cancelled=False)
    try:
        from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
        if kind in ('clip', 'gender'):
            # one worker keeps the model resident; chunks give progress + incremental saves
            if kind == 'gender':
                fm0 = _load_json(FMETA_PATH, {})
                todo = [i for i in todo if (fm0.get(i) or {}).get('b')]
                JOB['total'] = len(todo)
            chunk_fn = _clip_chunk if kind == 'clip' else _gender_chunk
            chunks = [todo[i:i + 32] for i in range(0, len(todo), 32)]
            with ProcessPoolExecutor(1) as ex:
                for part in ex.map(chunk_fn, chunks):
                    if JOB['cancel']:
                        JOB['cancelled'] = True
                        ex.shutdown(wait=False, cancel_futures=True)
                        break
                    cache.update(part)
                    JOB['done'] += len(part)
                    JOB['hb'] = time.time()
                    _save_json(path, cache)
        elif kind == 'subject':
            # person-detection worker — one model load per process, chunked for progress
            chunks = [todo[i:i + 16] for i in range(0, len(todo), 16)]
            with ProcessPoolExecutor(3) as ex:
                for part in ex.map(_subj_chunk, chunks):
                    if JOB['cancel']:
                        JOB['cancelled'] = True
                        ex.shutdown(wait=False, cancel_futures=True)
                        break
                    cache.update(part)
                    JOB['done'] += len(part)
                    JOB['hb'] = time.time()
                    _save_json(path, cache)
        else:
            fn = _phash_one if kind == 'phash' else _face_one
            # dlib is not thread-safe — face encodings run in processes, phash in threads
            Ex = ThreadPoolExecutor(8) if kind == 'phash' else ProcessPoolExecutor(4)
            with Ex as ex:
                for res in ex.map(fn, todo):
                    if JOB['cancel']:
                        JOB['cancelled'] = True
                        ex.shutdown(wait=False, cancel_futures=True)
                        break
                    if kind == 'face':
                        i, v, meta = res
                        cache[i] = v
                        if meta:
                            fmeta[i] = meta
                    else:
                        i, v = res
                        if v:
                            cache[i] = v
                    JOB['done'] += 1
                    JOB['hb'] = time.time()
                    if JOB['done'] % 25 == 0:
                        _save_json(path, cache)
                        if fmeta is not None:
                            _save_json(FMETA_PATH, fmeta)
        _save_json(path, cache)
        if fmeta is not None:
            _save_json(FMETA_PATH, fmeta)
    except Exception as e:
        JOB['err'] = str(e)
    JOB['running'] = False


def hash_groups(imgs, tol=10):
    """Union-find groups by phash hamming distance <= tol."""
    import numpy as np
    cache = _load_json(PHASH_PATH, {})
    ids = [str(i) for i in imgs if cache.get(str(i))]
    if len(ids) < 2:
        return []
    bits = np.array([list(np.unpackbits(np.array([int(cache[i], 16)], dtype=np.uint64).view(np.uint8)))
                     for i in ids], dtype=np.int32)
    sums = bits.sum(1)
    dist = sums[:, None] + sums[None, :] - 2 * (bits @ bits.T)
    par = list(range(len(ids)))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    ii, jj = np.where((dist <= tol) & (dist > 0))
    for a, b in zip(ii, jj):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[rb] = ra
    groups = {}
    for x in range(len(ids)):
        groups.setdefault(find(x), []).append(ids[x])
    out = []
    for g in groups.values():
        if len(g) < 2:
            continue
        ix = [ids.index(i) for i in g]
        coh = 1.0 - float(np.mean([dist[a, b] for a in ix for b in ix if a < b])) / 64
        out.append({'imgs': g, 'coh': round(coh, 3)})
    out.sort(key=lambda g: -g['coh'])  # tightest clusters first
    return out


def face_groups(imgs, tol=0.45):
    """Cluster cached face vectors; each cluster => group of imgs + top performer suggestion."""
    import numpy as np
    vecs = _load_json(FVEC_PATH, {})
    pts = []
    for i in imgs:
        for v in vecs.get(str(i), []) or []:
            pts.append((str(i), v))
    if len(pts) < 2:
        return []
    mat = np.array([v for _, v in pts])
    sq = (mat ** 2).sum(1)
    dist = np.sqrt(np.maximum(sq[:, None] + sq[None, :] - 2 * (mat @ mat.T), 0))
    par = list(range(len(pts)))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    ii, jj = np.where(dist < tol)
    for a, b in zip(ii, jj):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[rb] = ra
    # performer reference matrix
    npz = np.load(FACE_NPZ)
    pids = npz.files
    pmat = np.array([npz[k] for k in pids])
    names = perf_names()
    out = {}
    for x, (img, v) in enumerate(pts):
        g = out.setdefault(find(x), {'imgs': set(), 'vecs': [], 'ix': []})
        g['imgs'].add(img)
        g['vecs'].append(v)
        g['ix'].append(x)
    groups = []
    for g in out.values():
        if len(g['imgs']) < 2:
            continue
        vm = np.array(g['vecs'])
        ds = np.sqrt(np.maximum((vm ** 2).sum(1)[:, None] + (pmat ** 2).sum(1)[None, :] - 2 * (vm @ pmat.T), 0))
        bi = np.unravel_index(np.argmin(ds), ds.shape)
        sug = {'pid': pids[bi[1]], 'name': names.get(pids[bi[1]], '#' + pids[bi[1]]),
               'dist': float(ds[bi])} if ds[bi] < 0.55 else None
        ix = g['ix']
        coh = 1.0 - float(np.mean([dist[a, b] for a in ix for b in ix if a < b]))
        groups.append({'imgs': sorted(g['imgs'], key=int), 'faces': len(g['vecs']),
                       'sug': sug, 'coh': round(coh, 3)})
    groups.sort(key=lambda g: -g['coh'])  # tightest face clusters first
    return groups


_npz_cache = {'t': 0, 'pids': None, 'mat': None}
def _npz():
    """Performer reference encodings (FACE_NPZ), 5-min cached."""
    import numpy as np
    now = time.time()
    if _npz_cache['mat'] is None or now - _npz_cache['t'] > 300:
        npz = np.load(FACE_NPZ)
        _npz_cache['t'] = now
        _npz_cache['pids'] = npz.files
        _npz_cache['mat'] = np.array([npz[k] for k in npz.files])
    return _npz_cache['pids'], _npz_cache['mat']


def face_match(imgs, max_d=0.55):
    """{img: {pid, name, dist, faces}} — nearest reference performer per image.
    Each face votes for its closest encoding; the pid with most votes wins."""
    import numpy as np
    vecs = _load_json(FVEC_PATH, {})
    pids, pmat = _npz()
    names = perf_names()
    psq = (pmat ** 2).sum(1)
    out = {}
    for img in imgs:
        faces = [v for v in (vecs.get(str(img)) or []) if len(v) == 128]
        if not faces:
            continue
        fm = np.array(faces)
        ds = np.sqrt(np.maximum((fm ** 2).sum(1)[:, None] + psq[None, :] - 2 * (fm @ pmat.T), 0))
        votes = {}
        for d, bi in zip(ds.min(1), ds.argmin(1)):
            if d < max_d:
                v = votes.setdefault(pids[bi], [0, 9.0])
                v[0] += 1
                v[1] = min(v[1], float(d))
        if votes:
            pid, (n, d) = max(votes.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
            out[str(img)] = {'pid': pid, 'name': names.get(pid, '#' + pid),
                             'dist': round(d, 3), 'faces': n}
    return out


FMATCH_PATH = BULK_DIR / 'face_match.json'
_fmc = {'t': 0, 'map': None}
def _fm_disk():
    now = time.time()
    if _fmc['map'] is None or now - _fmc['t'] > 30:
        _fmc['t'] = now
        try:
            _fmc['map'] = json.loads(FMATCH_PATH.read_text())
        except Exception:
            _fmc['map'] = {}
    return _fmc['map']


def face_matches_for(imgs):
    """{img: {pid, dist}} — disk-cached face matches for pool enrichment.
    Entries are per-image: face vecs only grow (never rewrite), so cached rows
    stay valid; only unscanned imgs need computing. Persisted in batches."""
    cache = _fm_disk()
    want = [str(i) for i in imgs]
    miss = [i for i in want if i not in cache]
    if miss:
        fresh = face_match(miss)
        for i in miss:
            cache[i] = ({'pid': fresh[i]['pid'], 'dist': fresh[i]['dist']}
                        if i in fresh else None)
        try:
            FMATCH_PATH.write_text(json.dumps(cache))
        except Exception:
            pass
    # names aren't persisted in the cache rows (it predates them) — resolve at
    # read time against a ttl-cached performer map so badges/tooltips can label
    if not hasattr(face_matches_for, '_pn'):
        face_matches_for._pn = {'t': 0, 'map': {}}
    pn = face_matches_for._pn
    if time.time() - pn['t'] > 300:
        try:
            pn['map'] = perf_names()
            pn['t'] = time.time()
        except Exception:
            pass
    out = {}
    for i in want:
        row = cache.get(i)
        if row:
            d = dict(row)
            d['name'] = pn['map'].get(row['pid'], '#' + row['pid'])
            out[i] = d
    return out


def clip_groups(imgs, tol=0.80):
    """Union-find groups by CLIP cosine similarity >= tol."""
    import numpy as np
    vecs = _load_json(CVEC_PATH, {})
    ids = [str(i) for i in imgs if vecs.get(str(i))]
    if len(ids) < 2:
        return []
    mat = np.array([vecs[i] for i in ids], dtype=np.float32)
    sim = mat @ mat.T  # vectors are unit-norm
    par = list(range(len(ids)))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    ii, jj = np.where(sim >= tol)
    for a, b in zip(ii, jj):
        if a != b:
            ra, rb = find(a), find(b)
            if ra != rb:
                par[rb] = ra
    groups = {}
    for x in range(len(ids)):
        groups.setdefault(find(x), []).append(ids[x])
    # sort by cohesion (mean internal similarity) — real sets first, chained blobs last
    out = []
    for g in groups.values():
        if len(g) < 2:
            continue
        ix = [ids.index(i) for i in g]
        s = float(np.mean([sim[a, b] for a in ix for b in ix if a < b]))
        out.append({'imgs': g, 'coh': round(s, 3)})
    out.sort(key=lambda g: g['coh'], reverse=True)
    return out


def clip_similar(img, ids=None, n=60):
    """Rank images by CLIP cosine similarity to `img`. Scope = ids or all cached vecs."""
    return clip_similar_multi([img] if img else [], ids, n)


def vec_similar_multi(imgs, ids, n, vec_path, explode):
    """Generic multi-query cosine ranking over a vector store. explode stores
    (faces) hold several vecs per image — query and target sides both flatten,
    target score = best of its own faces. flat stores (clip) are 1 vec/image."""
    import numpy as np
    vecs = _load_json(vec_path, {})

    def unit(x):
        x = np.array(x, dtype=np.float32)
        return x / (np.linalg.norm(x) + 1e-9)

    def vecs_of(k):
        v = vecs.get(k)
        if not v:
            return []
        if explode and isinstance(v, list) and v and isinstance(v[0], list):
            return [unit(x) for x in v]
        return [unit(v)]

    qset = {str(i) for i in (imgs or [])}
    qs = []
    for k in qset:
        qs.extend(vecs_of(k))
    if not qs:
        return []
    pool = [str(i) for i in (ids if ids is not None else vecs.keys())
            if str(i) not in qset and vecs_of(str(i))]
    if not pool:
        return []
    qm = np.array(qs, dtype=np.float32)
    # coherence: tight query set -> centroid (denoised single concept),
    # mixed -> union (nearest query wins)
    if len(qs) > 1:
        pq = qm @ qm.T
        iu = np.triu_indices(len(qs), 1)
        coh = float(pq[iu].mean()) if len(iu[0]) else 1.0
    else:
        coh = 1.0
    if coh >= 0.7 and len(qs) > 1:
        centroid = qm.mean(axis=0)
        centroid /= (np.linalg.norm(centroid) + 1e-9)
        qrep = centroid.reshape(1, -1)
    else:
        qrep = qm
    # flat target matrix + image-index map for group-max
    flat, owners = [], []
    for i in pool:
        for v in vecs_of(i):
            flat.append(v)
            owners.append(i)
    mat = np.array(flat, dtype=np.float32)
    sims_flat = (mat @ qrep.T).max(axis=1)
    best = {}
    for s, o in zip(sims_flat, owners):
        if o not in best or s > best[o]:
            best[o] = float(s)
    ranked = sorted(best.items(), key=lambda kv: -kv[1])[:n]
    return [{'img': k, 'score': round(s, 4)} for k, s in ranked]


def clip_similar_multi(imgs, ids=None, n=60):
    """Multi-image 'more like these': rank cached vecs against a query set.
    Coherent selections (mean pairwise sim >= 0.7) use the centroid — averaging
    is meaningful in CLIP space and sharper for same-shoot queries. Mixed
    selections use union scoring (max similarity to any query) — 'more like
    ANY of these' instead of a blurred average of all of them."""
    import numpy as np
    vecs = _load_json(CVEC_PATH, {})
    qset = {str(i) for i in (imgs or [])}
    qs = [np.array(vecs[k], dtype=np.float32) for k in qset if vecs.get(k)]
    if not qs:
        return []
    pool = [str(i) for i in (ids if ids is not None else vecs.keys())
            if str(i) not in qset and vecs.get(str(i))]
    if not pool:
        return []
    mat = np.array([vecs[i] for i in pool], dtype=np.float32)
    if len(qs) == 1:
        sims = mat @ qs[0]
    else:
        qm = np.array(qs, dtype=np.float32)
        pq = qm @ qm.T
        iu = np.triu_indices(len(qs), 1)
        coh = float(pq[iu].mean()) if len(iu[0]) else 1.0
        if coh >= 0.7:
            centroid = qm.mean(axis=0)
            centroid /= (np.linalg.norm(centroid) + 1e-9)
            sims = mat @ centroid
        else:
            sims = (mat @ qm.T).max(axis=1)
    top = np.argsort(-sims)[:n]
    return [{'img': pool[i], 'score': round(float(sims[i]), 4)} for i in top]


CLIP_FLOOR, CLIP_MARGIN, CLIP_MFLOOR, CLIP_MMAX = 0.10, 0.015, 0.20, 4

_thresh_cache = {'mtime': None, 'data': {}}
def clip_thresh():
    """BulkTagger/clip_thresh.json — per-label floors from clip_calibrate.py.
    mtime-watched: recalibration applies without a restart."""
    f = BULK_DIR / 'clip_thresh.json'
    try:
        mt = f.stat().st_mtime
        if _thresh_cache['mtime'] != mt:
            try:
                _thresh_cache['data'] = json.loads(f.read_text(encoding='utf-8'))
            except Exception as e:
                print(f'clip_thresh: parse failed, keeping last good: {e}')
            _thresh_cache['mtime'] = mt
    except OSError:
        if _thresh_cache['data']:
            _thresh_cache.update(mtime=None, data={})
    return _thresh_cache['data']


def _thresh_mtime():
    try:
        return (BULK_DIR / 'clip_thresh.json').stat().st_mtime
    except OSError:
        return 0


def _pred_prep(tvecs):
    """Prebuilt text-matrix for repeated per-image scoring."""
    import numpy as np
    tags = list(tvecs)
    tmat = np.array([tvecs[t]['vec'] for t in tags], dtype=np.float32)
    cat_idx = {}
    for i, t in enumerate(tags):
        cat_idx.setdefault(tvecs[t]['cat'], []).append(i)
    th = clip_thresh()
    return tags, tmat, cat_idx, {t: (th.get(t) or {}).get('floor') for t in tags}


def _pred_of_vec(v, prep):
    """CLIP axis winners for one unit image vec → {axis: tag, 'multi': [tags]}.
    Same thresholds as clip_suggest — this is the filterable view of it."""
    import numpy as np
    tags, tmat, cat_idx, floors = prep
    sims = tmat @ np.array(v, dtype=np.float32)
    out = {}
    for cat, idxs in cat_idx.items():
        if CLIP_CATS.get(cat) == 'multi':
            picks = [tags[i] for s, i in
                     sorted(((sims[i], i) for i in idxs
                             if sims[i] >= (floors[tags[i]] or CLIP_MFLOOR)), reverse=True)[:CLIP_MMAX]]
            if picks:
                out.setdefault('multi', []).extend(picks)
        else:
            s = sorted(((sims[i], i) for i in idxs), reverse=True)
            bf = floors[tags[s[0][1]]] or CLIP_FLOOR
            if s[0][0] >= bf and (s[0][0] - (s[1][0] if len(s) > 1 else -1)) >= CLIP_MARGIN:
                out[cat] = tags[s[0][1]]
    return out


def _pred_sig():
    """Cache signature for preds — label set (names, not just count) + thresh file."""
    import zlib
    crc = zlib.crc32(' '.join(sorted(t for _, t, _ in CLIP_LABELS)).encode())
    return [len(CLIP_LABELS), _thresh_mtime(), crc]


def clip_preds(imgs):
    """{img: pred} — lazy cache. Backfills imgs that have clip vecs but no pred;
    a `_labels` sentinel invalidates all entries when CLIP_LABELS changes."""
    vecs = _load_json(CVEC_PATH, {})
    preds = _load_json(CPRED_PATH, {})
    # sentinel: label names + thresh-file mtime — either change re-scores all
    if preds.pop('_labels', None) != _pred_sig():
        preds = {}
    want = [str(i) for i in imgs]
    miss = [i for i in want if i not in preds and vecs.get(i)]
    if miss:
        tvecs = _load_json(CTEXT_PATH, {})
        prep = _pred_prep(tvecs) if tvecs else None
        for i in miss:
            preds[i] = _pred_of_vec(vecs[i], prep) if prep else {}
        preds['_labels'] = _pred_sig()
        try:
            json.dump(preds, open(CPRED_PATH, 'w', encoding='utf-8'))
        except Exception:
            pass
    return {i: preds.get(i) or None for i in want}


def clip_suggest(imgs, margin=CLIP_MARGIN, floor=CLIP_FLOOR, multi_floor=CLIP_MFLOOR, multi_max=CLIP_MMAX):
    """Suggest tags from cached CLIP image vecs vs cached text vecs.
    Exclusive cats → argmax if it beats runner-up by `margin` and scores >= `floor`.
    Multi cats → every label scoring >= `multi_floor` (top `multi_max`).
    Returns {img: [{cat, tag, score}]}."""
    import numpy as np
    tvecs = _load_json(CTEXT_PATH, {})
    ivecs = _load_json(CVEC_PATH, {})
    if not tvecs:
        return {}
    tags = list(tvecs)
    cats = [tvecs[t]['cat'] for t in tags]
    tmat = np.array([tvecs[t]['vec'] for t in tags], dtype=np.float32)
    cat_idx = {}
    for i, c in enumerate(cats):
        cat_idx.setdefault(c, []).append(i)
    th = clip_thresh()
    floors = {t: (th.get(t) or {}).get('floor') for t in tags}
    out = {}
    for img in imgs:
        v = ivecs.get(str(img))
        if not v:
            continue
        sims = tmat @ np.array(v, dtype=np.float32)
        sugs = []
        for cat, idxs in cat_idx.items():
            if CLIP_CATS.get(cat) == 'multi':
                picks = sorted(((sims[i], i) for i in idxs
                                if sims[i] >= (floors[tags[i]] or multi_floor)), reverse=True)
                sugs += [{'cat': cat, 'tag': tags[i], 'score': float(s)} for s, i in picks[:multi_max]]
            else:
                s = sorted(((sims[i], i) for i in idxs), reverse=True)
                best_s, best_i = s[0]
                runner = s[1][0] if len(s) > 1 else -1
                bf = floors[tags[best_i]] or floor
                if best_s >= bf and (best_s - runner) >= margin:
                    sugs.append({'cat': cat, 'tag': tags[best_i], 'score': float(best_s)})
        if sugs:
            out[str(img)] = sugs
    return out


def apply_img_tag(img, tid):
    cur = gql('query($id:ID!){ findImage(id:$id) { tags { id } } }', {'id': img})
    tags = {t['id'] for t in (cur['data'].get('findImage') or {}).get('tags') or []}
    added = tid not in tags
    tags.add(tid)
    r = gql('mutation($id:ID!,$t:[ID!]!){ imageUpdate(input:{id:$id, tag_ids:$t}) { id } }',
            {'id': img, 't': sorted(tags)})
    if r.get('errors'):
        raise RuntimeError(str(r['errors']))
    return added


def remove_img_tag(img, tid):
    cur = gql('query($id:ID!){ findImage(id:$id) { tags { id } } }', {'id': img})
    tags = [t['id'] for t in (cur['data'].get('findImage') or {}).get('tags') or [] if t['id'] != tid]
    r = gql('mutation($id:ID!,$t:[ID!]!){ imageUpdate(input:{id:$id, tag_ids:$t}) { id } }',
            {'id': img, 't': tags})
    if r.get('errors'):
        raise RuntimeError(str(r['errors']))


MISSING_F_TAG = '709'


def auto_flag_missing(img):
    """Tag 709 when a rejected image has no performer assigned."""
    cur = gql('query($id:ID!){ findImage(id:$id) { performers { id } } }', {'id': img})
    if (cur['data'].get('findImage') or {}).get('performers'):
        return False
    if apply_img_tag(img, MISSING_F_TAG):
        journal({'action': 'add_tag', 'img': img, 'tid': MISSING_F_TAG,
                 'added': True, 'auto': 'reject'})
        return True
    return False


def handle_decision(body):
    img, action = str(body.get('img', '')), body.get('action')
    if action == 'pos':
        json.dump({'pos': int(body.get('pos', 0)), 'img': str(body.get('img', ''))},
                  open(STATE_PATH, 'w'))
        return {'ok': True}
    if action == 'studio':
        sid = body.get('sid')
        sid = str(sid) if sid else None
        old = get_studio(img)
        set_studio(img, sid)
        journal({'action': 'studio', 'img': img, 'sid': sid, 'old_sid': old})
        return {'ok': True}
    if action in ('batch_approve', 'batch_reject'):
        pid = str(body.get('pid') or '')
        imgs = [str(i) for i in body.get('imgs', [])]
        if action == 'batch_approve':
            d = gql('query($id:ID!){ findPerformer(id:$id) { id } }', {'id': pid})
            if not d['data'].get('findPerformer'):
                return {'ok': False, 'err': 'performer #' + pid + ' no longer exists (deleted?)'}
        queue = {it['img']: it for it in json.load(open(QUEUE_PATH))}
        rej = load_rejects()
        done_ct = 0
        flagged = 0
        for i in imgs:
            it = queue.get(i)
            if not it:
                continue
            if action == 'batch_approve':
                added = apply_tag(i, pid)
                others = [str(c['pid']) for c in it['cands'] if str(c['pid']) != pid]
                rej[i] = sorted(set(rej.get(i, [])) | set(others), key=int)
                journal({'action': 'approve', 'img': i, 'pid': pid, 'added': added})
                journal({'action': 'finalize', 'img': i, 'blacklisted': others})
            else:
                pids = [str(c['pid']) for c in it['cands']]
                rej[i] = sorted(set(rej.get(i, [])) | set(pids), key=int)
                journal({'action': 'reject', 'img': i, 'blacklisted': pids})
                if auto_flag_missing(i):
                    flagged += 1
            done_ct += 1
        save_rejects(rej)
        return {'ok': True, 'done': done_ct, 'flagged': flagged}
    if action == 'batch_studio':
        sid = str(body.get('sid') or '')
        imgs = [str(i) for i in body.get('imgs', [])]
        n = 0
        for i in imgs:
            try:
                old = get_studio(i)
                set_studio(i, sid)
                journal({'action': 'studio', 'img': i, 'sid': sid, 'old_sid': old})
                n += 1
            except Exception:
                pass
        return {'ok': True, 'done': n}
    if action == 'add_tag':
        tid = str(body['tid'])
        added = apply_img_tag(img, tid)
        journal({'action': 'add_tag', 'img': img, 'tid': tid, 'added': added})
        return {'ok': True}
    if action == 'remove_tag':
        tid = str(body['tid'])
        remove_img_tag(img, tid)
        journal({'action': 'remove_tag', 'img': img, 'tid': tid})
        return {'ok': True}
    if action == 'approve':
        pid = str(body['pid'])
        d = gql('query($id:ID!){ findPerformer(id:$id) { id } }', {'id': pid})
        if not d['data'].get('findPerformer'):
            return {'ok': False, 'err': 'performer #' + pid + ' no longer exists (deleted?)'}
        added = apply_tag(img, pid)
        journal({'action': 'approve', 'img': img, 'pid': pid, 'added': added})
        return {'ok': True}
    if action == 'unapprove':
        pid = str(body['pid'])
        remove_tag(img, pid)
        journal({'action': 'unapprove', 'img': img, 'pid': pid})
        return {'ok': True}
    if action == 'finalize':
        # blacklist the candidates the user did NOT pick
        picks = {str(p) for p in body.get('picks', [])}
        queue = {it['img']: it for it in json.load(open(QUEUE_PATH))}
        others = [str(c['pid']) for c in queue.get(img, {}).get('cands', []) if str(c['pid']) not in picks]
        rej = load_rejects()
        cur = set(rej.get(img, [])) | set(others)
        rej[img] = sorted(cur, key=int)
        save_rejects(rej)
        journal({'action': 'finalize', 'img': img, 'blacklisted': others})
        return {'ok': True}
    if action == 'reject':
        queue = {it['img']: it for it in json.load(open(QUEUE_PATH))}
        pids = [str(c['pid']) for c in queue.get(img, {}).get('cands', [])]
        rej = load_rejects()
        cur = set(rej.get(img, [])) | set(pids)
        rej[img] = sorted(cur, key=int)
        save_rejects(rej)
        journal({'action': 'reject', 'img': img, 'blacklisted': pids})
        flagged = auto_flag_missing(img)
        return {'ok': True, 'flagged': flagged}
    if action == 'undo':
        st = image_stacks().get(img, [])
        if not st:
            return {'ok': False, 'err': 'no decision to undo'}
        last = st[-1]
        rej = load_rejects()
        for p in last.get('blacklisted', []):
            if img in rej and p in rej[img]:
                rej[img].remove(p)
        if img in rej and not rej[img]:
            del rej[img]
        save_rejects(rej)
        if last['action'] == 'approve' and last.get('added'):
            remove_tag(img, last['pid'])
        elif last['action'] == 'unapprove':
            apply_tag(img, last['pid'])
        elif last['action'] == 'add_tag' and last.get('added'):
            remove_img_tag(img, last['tid'])
        elif last['action'] == 'remove_tag':
            apply_img_tag(img, last['tid'])
        elif last['action'] == 'studio':
            set_studio(img, last.get('old_sid'))
        journal({'action': 'undo', 'img': img})
        return {'ok': True, 'undone': {k: last[k] for k in ('action', 'pid', 'sid', 'old_sid') if k in last}}
    return {'ok': False, 'err': 'unknown action'}


INDEX_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Stash Image Tools</title>
<style>
body{background:#1a1a1a;color:#e0e0e0;font-family:-apple-system,'Segoe UI',sans-serif;display:flex;flex-direction:column;align-items:center;padding-top:10vh}
h1{font-size:22px;margin-bottom:30px}
a.tool{display:block;width:420px;background:#2a2a2a;border:1px solid #3a3a3a;border-radius:8px;padding:18px 22px;margin:10px 0;color:#e0e0e0;text-decoration:none}
a.tool:hover{border-color:#5050dd}
a.tool b{font-size:16px}
a.tool span{display:block;font-size:12px;color:#888;margin-top:4px}
</style></head><body>
<h1>Stash Image Tools</h1>
<a class="tool" href="/review"><b>Face Match Review</b><span>Approve/reject face-match candidates — writes tags & blacklist</span></a>
<a class="tool" href="/bulk"><b>Bulk Tagger</b><span>Pool → group → select → apply performers, studios, tags & ratings in bulk</span></a>
<a class="tool" href="/compare/comparison.html"><b>Face Restoration Comparison</b><span>GFPGAN / Real-ESRGAN / CodeFormer output comparison</span></a>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b'', ctype='text/plain'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _proxy(self, url):
        try:
            r = urllib.request.urlopen(url)
            data = r.read()
            ctype = r.headers.get('Content-Type', 'image/jpeg')
            self._send(200, data, ctype)
        except urllib.error.HTTPError as e:
            self._send(e.code, e.read())
        except Exception as e:
            self._send(502, str(e).encode())

    def do_GET(self):
        p = self.path.split('?')[0]
        if p == '/' or p == '/index.html':
            self._send(200, INDEX_HTML.encode(), 'text/html')
        elif p == '/review' or p == '/review/':
            self._send(200, (REVIEW_DIR / 'review.html').read_bytes(), 'text/html')
        elif p == '/bulk' or p == '/bulk/':
            self._send(200, (BULK_DIR / 'bulk.html').read_bytes(), 'text/html')
        elif p == '/bulk/alltags':
            try:
                # ship ALL tags plus the resolved blocked id set — the client
                # hides them in the tagger but still names them on images
                ids, names = blocked_tags()
                at = all_tags()
                ids |= {k for k, v in at.items() if v['name'].lower() in names}
                out = [{'id': k, **v} for k, v in at.items()]
                sc = tag_schema()
                schema = {k: sc[k] for k in ('gates', 'gate_groups', 'views', 'quickFilters') if k in sc}
                self._send(200, json.dumps({'tags': out, 'schema': schema, 'blocked': sorted(ids)}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'tags': [], 'err': str(e)}).encode(), 'application/json')
        elif p == '/bulk/perflist':
            try:
                self._send(200, json.dumps({'performers': perf_list()}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'performers': [], 'err': str(e)}).encode(), 'application/json')
        elif p == '/bulk/search' or p == '/bulk/galleries':
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query).get('q', [''])[0]
            try:
                fn = bulk_search if p == '/bulk/search' else gallery_search
                self._send(200, json.dumps(fn(q)).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'err': str(e)}).encode(), 'application/json')
        elif p == '/review/manifest':
            items, _ = pending_items()
            self._send(200, json.dumps({'items': items}).encode(), 'application/json')
        elif p.startswith('/review/iminfo/'):
            try:
                d = gql('query($id:ID!){ findImage(id:$id) { studio { id name } tags { id } performers { id name } } }',
                        {'id': p[len('/review/iminfo/'):]})
                im = d['data'].get('findImage') or {}
                st = im.get('studio') or {}
                tids = [t['id'] for t in im.get('tags') or []]
                perfs = [{'pid': x['id'], 'name': x['name']} for x in im.get('performers') or []]
                self._send(200, json.dumps({'studio': st, 'tags': tids, 'performers': perfs}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'studio': {}, 'tags': [], 'performers': []}).encode(), 'application/json')
        elif p == '/review/groups':
            try:
                self._send(200, json.dumps({'groups': group_view()}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'groups': [], 'err': str(e)}).encode(), 'application/json')
        elif p == '/review/allperfs':
            try:
                d = gql('{ findPerformers(filter:{per_page:-1}) { performers { id name gender alias_list } } }')
                perfs = sorted(
                    [{'pid': x['id'], 'name': x['name'], 'gender': x.get('gender') or '',
                      'aliases': x.get('alias_list') or []}
                     for x in d['data']['findPerformers']['performers']],
                    key=lambda x: x['name'].lower())
                self._send(200, json.dumps({'performers': perfs}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'performers': [], 'err': str(e)}).encode(), 'application/json')
        elif p == '/review/position':
            st = {}
            if STATE_PATH.exists():
                try:
                    st = json.load(open(STATE_PATH))
                except Exception:
                    pass
            items, full = pending_items()
            imgs = [str(i['img']) for i in items]
            saved = str(st.get('img', ''))
            pos = st.get('pos', 0)
            if saved in imgs:
                pos = imgs.index(saved)
            else:
                full_imgs = [str(i['img']) for i in full]
                if saved in full_imgs:
                    after = set(full_imgs[full_imgs.index(saved) + 1:])
                    pos = next((i for i, g in enumerate(imgs) if g in after),
                               max(len(imgs) - 1, 0))
                else:
                    pos = min(max(pos, 0), max(len(imgs) - 1, 0))
            self._send(200, json.dumps({'pos': pos,
                                        'img': imgs[pos] if imgs else ''}).encode(), 'application/json')
        elif p == '/review/history':
            try:
                self._send(200, json.dumps(history_stack()).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'stack': [], 'total': 0}).encode(), 'application/json')
        elif p == '/bulk/job':
            self._send(200, json.dumps(JOB).encode(), 'application/json')
        elif p == '/bulk/recent':
            try:
                out = {}
                d = gql('{ findPerformers(filter:{per_page:10, sort:"created_at", direction:DESC}) { performers { id name } } }')
                out['performers'] = d['data']['findPerformers']['performers']
                d = gql('{ findStudios(filter:{per_page:10, sort:"created_at", direction:DESC}) { studios { id name } } }')
                out['studios'] = d['data']['findStudios']['studios']
                d = gql('{ findTags(filter:{per_page:20, sort:"created_at", direction:DESC}) { tags { id name } } }')
                out['tags'] = d['data']['findTags']['tags']
                self._send(200, json.dumps(out).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'err': str(e)}).encode(), 'application/json')
        elif p == '/bulk/labels':
            self._send(200, json.dumps({'cats': CLIP_CATS, 'labels': CLIP_LABELS}).encode(), 'application/json')
        elif p == '/review/recent':
            try:
                self._send(200, json.dumps({'performers': recent_performers()}).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'performers': [], 'err': str(e)}).encode(), 'application/json')
        elif p == '/review/search':
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query).get('q', [''])[0]
            try:
                self._send(200, json.dumps(search_both(q)).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'performers': [], 'studios': [], 'err': str(e)}).encode(), 'application/json')
        elif p.startswith('/img/'):
            self._proxy(f'{STASH}/image/{p[5:]}/image')
        elif p.startswith('/thumb/'):
            self._proxy(f'{STASH}/image/{p[7:]}/thumbnail')
        elif p.startswith('/perf/'):
            self._proxy(f'{STASH}/performer/{p[6:]}/image')
        elif p.startswith('/stud/'):
            self._proxy(f'{STASH}/studio/{p[6:]}/image')
        elif p.startswith('/tag/'):
            self._proxy(f'{STASH}/tag/{p[5:]}/image')
        elif p.startswith('/compare/'):
            rel = p[len('/compare/'):] or 'comparison.html'
            f = (REIMAGING_DIR / rel)
            try:
                f = f.resolve()
                if not str(f).startswith(str(REIMAGING_DIR.resolve())) or not f.is_file():
                    self._send(404, b'not found'); return
                ctype = mimetypes.guess_type(str(f))[0] or 'application/octet-stream'
                self._send(200, f.read_bytes(), ctype)
            except Exception as e:
                self._send(404, str(e).encode())
        elif p == '/compare':
            self.send_response(302)
            self.send_header('Location', '/compare/comparison.html')
            self.end_headers()
        else:
            self._send(404, b'not found')

    def do_POST(self):
        p = self.path.split('?')[0]
        if p in ('/review/decision', '/bulk/pool', '/bulk/apply', '/bulk/scan', '/bulk/groups', '/bulk/suggest', '/bulk/similar', '/bulk/facematch', '/bulk/perfdetail'):
            n = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(n) or b'{}')
            try:
                if p == '/review/decision':
                    out = handle_decision(body)
                elif p == '/bulk/pool':
                    if body.get('stream'):
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/x-ndjson')
                        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                        self.end_headers()
                        bulk_pool_stream(self.wfile, body)
                        return
                    out = bulk_pool(body)
                elif p == '/bulk/apply':
                    out = bulk_apply(body)
                elif p == '/bulk/scan':
                    # a job whose heartbeat is stale >3min is dead — clear it instead of blocking forever
                    if JOB['running'] and time.time() - (JOB.get('hb') or 0) > 180:
                        JOB.update(running=False, err='stalled')
                    if body.get('cancel'):
                        JOB['cancel'] = True
                        out = {'ok': True, 'cancelling': True}
                    elif JOB['running']:
                        out = {'ok': False, 'err': 'scan already running', 'busy': True}
                    else:
                        import threading
                        JOB['running'] = True  # claim the slot now — run_scan re-sets it, but a second request must not slip in first
                        JOB['hb'] = time.time()
                        threading.Thread(target=run_scan, args=(body.get('kind', 'phash'), body.get('imgs', [])), daemon=True).start()
                        out = {'ok': True, 'started': True}
                elif p == '/bulk/groups':
                    kind = body.get('kind')
                    imgs = [str(i) for i in body.get('imgs', [])]
                    if kind == 'phash':
                        cached = _load_json(PHASH_PATH, {})
                        miss = [i for i in imgs if i not in cached]
                        out = {'groups': hash_groups(imgs, int(body.get('tol') or 10)), 'uncached': len(miss)}
                    elif kind == 'face':
                        cached = _load_json(FVEC_PATH, {})
                        miss = [i for i in imgs if i not in cached]
                        out = {'groups': face_groups(imgs, float(body.get('tol') or 0.45)), 'uncached': len(miss)}
                    elif kind == 'clip':
                        cached = _load_json(CVEC_PATH, {})
                        miss = [i for i in imgs if i not in cached]
                        out = {'groups': clip_groups(imgs, float(body.get('tol') or 0.80)), 'uncached': len(miss)}
                    else:
                        out = {'groups': []}
                elif p == '/bulk/suggest':
                    out = {'suggestions': clip_suggest([str(i) for i in body.get('imgs', [])])}
                elif p == '/bulk/similar':
                    qimgs = body.get('imgs') or ([body['img']] if body.get('img') else [])
                    if body.get('face'):
                        res = vec_similar_multi(qimgs, body.get('ids'), int(body.get('n') or 60), FVEC_PATH, True)
                    else:
                        res = vec_similar_multi(qimgs, body.get('ids'), int(body.get('n') or 60), CVEC_PATH, False)
                    out = {'results': res}
                elif p == '/bulk/facematch':
                    out = {'results': face_match(body.get('imgs') or [])}
                elif p == '/bulk/perfdetail':
                    out = {'results': perf_detail(body.get('ids') or [])}
                self._send(200, json.dumps(out).encode(), 'application/json')
            except Exception as e:
                self._send(200, json.dumps({'ok': False, 'err': str(e)}).encode(), 'application/json')
        else:
            self._send(404, b'not found')


if __name__ == '__main__':
    if '--rebuild' in sys.argv:
        rebuild_queue()
    REVIEW_DIR.mkdir(exist_ok=True)
    QUEUE_PATH.touch(exist_ok=True)
    if QUEUE_PATH.stat().st_size == 0:
        QUEUE_PATH.write_text('[]')
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print(f'Stash image tools on http://localhost:{PORT}')
    print(f'  launcher:   http://localhost:{PORT}/')
    print(f'  review:     http://localhost:{PORT}/review')
    print(f'  compare:    http://localhost:{PORT}/compare')
    srv.serve_forever()
