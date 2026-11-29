"""Stash client: GraphQL with timeouts, per-thread keep-alive, typed errors."""
import http.client
import json
import threading
import time
import urllib.parse

from . import config


class StashError(Exception):
    """Raised for transport failures, non-200 responses and GraphQL `errors`."""

    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class Stash:
    def __init__(self, base=None, timeout=120):
        u = urllib.parse.urlparse(base or config.STASH)
        self.host, self.port = u.hostname, u.port or (443 if u.scheme == 'https' else 80)
        self.https = u.scheme == 'https'
        self.timeout = timeout
        self._tl = threading.local()

    # ---- connection handling ----
    def _conn(self, timeout):
        c = getattr(self._tl, 'c', None)
        if c is None:
            cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
            c = self._tl.c = cls(self.host, self.port, timeout=timeout)
        c.timeout = timeout
        if c.sock is not None:
            c.sock.settimeout(timeout)
        return c

    def _drop(self):
        c = getattr(self._tl, 'c', None)
        if c is not None:
            try:
                c.close()
            finally:
                self._tl.c = None

    def request(self, method, path, body=None, headers=None, timeout=None, retries=1):
        """Low-level request -> (status, headers, bytes). Retries once on dead keep-alive sockets."""
        timeout = timeout or self.timeout
        last = None
        for attempt in range(retries + 1):
            try:
                c = self._conn(timeout)
                c.request(method, path, body=body, headers=headers or {})
                r = c.getresponse()
                data = r.read()
                return r.status, r, data
            except (http.client.HTTPException, OSError) as e:
                last = e
                self._drop()
                if attempt < retries:
                    time.sleep(0.2)
        raise StashError(f'Stash unreachable: {last}')

    # ---- GraphQL ----
    def gql(self, query, variables=None, timeout=None):
        payload = json.dumps({'query': query, 'variables': variables or {}}).encode()
        status, _, data = self.request('POST', '/graphql', payload,
                                       {'Content-Type': 'application/json'}, timeout)
        if status != 200:
            raise StashError(f'Stash HTTP {status}: {data[:300].decode(errors="replace")}', status)
        out = json.loads(data)
        if out.get('errors'):
            raise StashError('; '.join(e.get('message', str(e)) for e in out['errors'])[:500])
        return out['data']

    def fetch(self, path, headers=None, timeout=30):
        """Raw GET for the image proxy -> (status, response, bytes)."""
        return self.request('GET', path, None, headers, timeout)


_default = None


def client():
    global _default
    if _default is None:
        _default = Stash()
    return _default
