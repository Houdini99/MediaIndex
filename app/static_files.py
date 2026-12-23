"""CSS and JavaScript: versioned URLs, long caching, gzip.

`url_for('static', …)` gets a `v` that is a hash of the file's content, so
its URL changes exactly when the file does. A response to the current
version may then be cached for good (app._apply_cache_policy); any other
static URL is checked with the server before each reuse. Text files are
sent gzipped to browsers that accept it, about a quarter of the size.
"""
import gzip
import hashlib
import os
import threading

from flask import request

#: What compresses. The icons are PNG and ICO, which don't.
_TEXT = ('.css', '.js', '.json', '.svg')

#: absolute path -> ((mtime_ns, size), version, gzipped bytes or None).
#: A few dozen files, read once per worker and again when one changes.
_cache = {}
_lock = threading.Lock()


def _load(folder, filename):
    """(version, gzipped bytes or None) of a static file, or None when
    there is no such file."""
    path = os.path.normpath(os.path.join(folder, filename))
    if not path.startswith(os.path.join(folder, '')):
        return None
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        with _lock:
            hit = _cache.get(path)
        if hit and hit[0] == stamp:
            return hit[1:]
        with open(path, 'rb') as fh:
            data = fh.read()
    except OSError:
        return None
    packed = (gzip.compress(data, 9, mtime=0)
              if path.endswith(_TEXT) else None)
    entry = (stamp, hashlib.sha256(data).hexdigest()[:12], packed)
    with _lock:
        _cache[path] = entry
    return entry[1:]


def _requested(app):
    if request.endpoint != 'static':
        return None
    return _load(app.static_folder, (request.view_args or {}).get('filename', ''))


def is_current_version(app):
    """Whether this request is for a static file under the URL that pins
    its present content."""
    found = _requested(app)
    return bool(found) and request.args.get('v') == found[0]


def _compress(app, response):
    found = _requested(app)
    if not found or found[1] is None:
        return
    response.vary.add('Accept-Encoding')
    if (response.status_code != 200 or 'Range' in request.headers
            or not request.accept_encodings['gzip']):
        return
    etag, _ = response.get_etag()
    response.direct_passthrough = False
    response.set_data(b'' if request.method == 'HEAD' else found[1])
    response.headers['Content-Length'] = str(len(found[1]))
    response.headers['Content-Encoding'] = 'gzip'
    # Byte ranges and a strong ETag would be about the unpacked file.
    response.headers.pop('Accept-Ranges', None)
    if etag:
        response.set_etag(etag, weak=True)


def init_static(app):
    @app.url_defaults
    def add_version(endpoint, values):
        if endpoint == 'static' and 'v' not in values:
            found = _load(app.static_folder, values.get('filename', ''))
            if found:
                values['v'] = found[0]

    @app.after_request
    def compress(response):
        _compress(app, response)
        return response
