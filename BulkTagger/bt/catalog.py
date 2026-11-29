"""Cached catalog of every tag / performer / studio so the UI can search locally."""
import threading
import time

from . import stash

_LOCK = threading.Lock()
_CACHE = {'at': 0, 'data': None}
TTL = 300


def _load():
    s = stash.client()
    tags = s.gql('{ findTags(filter:{per_page:-1}) { tags { id name aliases image_count '
                 'parents { id } children { id } } } }')['findTags']['tags']
    perfs = s.gql('{ findPerformers(filter:{per_page:-1}) { performers { id name gender '
                  'disambiguation alias_list image_count favorite } } }')['findPerformers']['performers']
    studs = s.gql('{ findStudios(filter:{per_page:-1}) { studios { id name aliases image_count '
                  'parent_studio { id } } } }')['findStudios']['studios']
    return {
        'ver': int(time.time()),
        'tags': [{'id': str(t['id']), 'name': t['name'], 'al': t.get('aliases') or [],
                  'n': t.get('image_count') or 0,
                  'p': [str(p['id']) for p in t.get('parents') or []],
                  'c': [str(c['id']) for c in t.get('children') or []]} for t in tags],
        'performers': [{'id': str(p['id']), 'name': p['name'], 'g': p.get('gender') or '',
                        'd': p.get('disambiguation') or '', 'al': p.get('alias_list') or [],
                        'n': p.get('image_count') or 0, 'fav': bool(p.get('favorite'))} for p in perfs],
        'studios': [{'id': str(s['id']), 'name': s['name'], 'al': s.get('aliases') or [],
                     'n': s.get('image_count') or 0,
                     'p': str((s.get('parent_studio') or {}).get('id') or '')} for s in studs],
    }


def get(force=False):
    with _LOCK:
        if force or _CACHE['data'] is None or time.time() - _CACHE['at'] > TTL:
            _CACHE['data'] = _load()
            _CACHE['at'] = time.time()
        return _CACHE['data']


def invalidate():
    with _LOCK:
        _CACHE['at'] = 0


def tag_by_name():
    return {t['name']: t['id'] for t in get()['tags']}


def performer_names():
    return {p['id']: p['name'] for p in get()['performers']}


def ancestors(tid, tags=None):
    """Full ancestor closure (excluding tid itself) following every parent edge."""
    tags = tags or {t['id']: t for t in get()['tags']}
    out, stack = set(), list(tags.get(str(tid), {}).get('p', []))
    while stack:
        t = stack.pop()
        if t in out:
            continue
        out.add(t)
        stack.extend(tags.get(t, {}).get('p', []))
    return out
