"""Application factory."""
import logging
import os

import psycopg
from flask import Flask
from werkzeug.middleware.dispatcher import DispatcherMiddleware

from .config import Config
from .extensions import csrf, limiter
from .proxy import DEFAULT_TRUSTED, TrustedProxyFix, parse_networks
from .static_files import init_static, is_current_version


def create_app():
    Config.validate()

    app = Flask(__name__, static_folder='static', template_folder='templates')

    app.config.from_object(Config)

    # ── Ensure upload/thumb/data/staging directories exist ─────────────────
    for folder in (Config.UPLOAD_FOLDER, Config.THUMB_FOLDER, Config.DATA_DIR,
                   Config.STAGING_DIR, Config.STAGING_THUMB_DIR):
        os.makedirs(folder, exist_ok=True)

    # ── Database schema (idempotent; also backfills ftype) ───────────────
    from .db_utils import ensure_pg_schema
    ensure_pg_schema()

    # ── Middleware stack (order matters) ───────────────────────────────────
    # DispatcherMiddleware routes /dav to the WsgiDAV app before Flask sees
    # the request; ProxyFix wraps the WHOLE stack so both branches see the
    # real client IP (the DAV domain controller needs it for ban/throttle).
    if Config.DAV_ENABLED:
        from .dav import build_dav_app
        app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {'/dav': build_dav_app()})
    # ProxyFix runs only for requests whose peer is a trusted proxy; anyone
    # else keeps their real REMOTE_ADDR and loses the forwarded headers, so
    # the ban system and rate limiter can't be fed a spoofed address by a
    # client that reaches the app without going through NPM.
    trusted = parse_networks(Config.TRUSTED_PROXIES) or \
        parse_networks(','.join(DEFAULT_TRUSTED))
    app.wsgi_app = TrustedProxyFix(
        app.wsgi_app,
        trusted,
        x_for=1,    # Trust 1 proxy (NPM)
        x_proto=1,
        x_host=1,
        x_prefix=1
    )

    # ── Bind extensions ───────────────────────────────────────────────────
    csrf.init_app(app)
    limiter.init_app(app)

    # ── Register blueprints ───────────────────────────────────────────────
    from .auth import auth_bp
    from .media import media_bp
    from .main import main_bp
    from .admin import admin_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(admin_bp)

    # ── WebDAV staging scanner (one instance across gunicorn workers) ──────
    if Config.STAGING_SCANNER_ENABLED:
        from .media.staging import start_scanner
        start_scanner()

    init_static(app)

    # ── Unstorable input ──────────────────────────────────────────────────
    # A NUL character or an id beyond bigint, which only a hand-made request
    # sends: the request is bad, not the server.
    @app.errorhandler(psycopg.DataError)
    def unstorable_input(exc):
        logging.warning("database refused a value: %s", exc)
        return 'Bad request', 400

    # ── Template filter ───────────────────────────────────────────────────
    @app.template_filter('basename')
    def basename_filter(path):
        return os.path.basename(path)

    # ── Security headers ──────────────────────────────────────────────────
    @app.after_request
    def add_security_headers(response):
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains; preload'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "base-uri 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "connect-src 'self'; "
            "font-src 'self';"
        )
        _apply_cache_policy(response, app)
        response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive, nosnippet'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        # Explicitly OFF, not omitted. The legacy XSS auditor was removed
        # from Chrome and Edge and was itself a source of
        # information-disclosure bugs; `1; mode=block` asks the few engines
        # that still honour it to do something actively unwanted. The real
        # defence is the CSP above, which doesn't permit inline script.
        response.headers['X-XSS-Protection'] = '0'
        return response

    return app


#: Endpoints serving immutable bytes. A thumbnail is `<sha256>.png` (plus
#: `.enc` when private; a replacement gets a new `.vN` name), so its URL can
#: only ever return the same bytes. A media file keeps its uploader's name,
#: which a later upload may take over once the item is deleted, so a
#: `/media/` response is immutable only when the URL pins the content with
#: `?v=<hash prefix>` (naming.media_version) — serve_media decides, and
#: flags it in `g.immutable_media`. Editing tags or flipping privacy does
#: not mutate a file — a privacy flip renames it, which changes the URL.
#:
#: Deliberately excludes the staging endpoints (`media.staging_thumb`,
#: `media.staging_file`): those are keyed by row id, not content hash, and a
#: WebDAV client overwriting a queued file reuses the same id.
IMMUTABLE_ENDPOINTS = frozenset({'media.serve_media', 'media.serve_thumb'})

#: A `/media/` response whose URL does not pin the content (a link a bot
#: posted, an old bookmark): kept, but checked with the server before each
#: reuse — a 304 for a public file, which carries an ETag.
REVALIDATE_CACHE = 'private, no-cache'

#: One year, the maximum worth expressing. `private` keeps these out of any
#: shared cache, which matters because the same routes serve other users'
#: private media to their owner.
IMMUTABLE_CACHE = 'private, max-age=31536000, immutable'


def _apply_cache_policy(response, app):
    """`no-store` for pages, long-lived caching for immutable media.

    The blanket `no-store` this replaces was applied to *every* response,
    including `/media/<fname>` and `/thumbs/<fname>` — 87 MB of thumbnails
    and 54 GB of media that are immutable by construction were re-fetched on
    every navigation, and every video scrub re-downloaded ranges the browser
    already had.

    Only successful bodies are cached: an error is a transient condition, and
    `304 Not Modified` carries no body to cache. `Vary: Cookie` is already
    set by Flask wherever the session is touched, so a cached response cannot
    leak across accounts.
    """
    from flask import g, request
    if request.endpoint == 'static' and response.status_code in (200, 206, 304):
        # CSS, JavaScript and icons. The pages link them by a URL that
        # changes with the content (static_files.py).
        response.headers['Cache-Control'] = (
            IMMUTABLE_CACHE if is_current_version(app) else REVALIDATE_CACHE)
        return
    if (request.endpoint in IMMUTABLE_ENDPOINTS
            and response.status_code in (200, 206)):
        if (request.endpoint == 'media.serve_media'
                and not g.get('immutable_media')):
            response.headers['Cache-Control'] = REVALIDATE_CACHE
            response.headers.pop('Pragma', None)
            return
        response.headers['Cache-Control'] = IMMUTABLE_CACHE
        # Werkzeug's send_file sets `no-cache` when no max_age is given.
        response.headers.pop('Pragma', None)
        return
    # `Pragma: no-cache` is deliberately not set: it is an HTTP/1.0 *request*
    # header and means nothing in a response. `Cache-Control` covers every
    # cache written since 1997.
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
