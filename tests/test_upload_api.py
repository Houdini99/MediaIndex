"""POST /api/upload — the JSON upload endpoint the Discord bot uses instead
of scraping CSRF tokens and flash markup out of the web form.

Covers app-password authentication (and its refusal modes), the per-file
result contract, delegated attribution, and the duplicate report — which
must name the colliding item for public media and stay silent about tags
and ownership for private media.
"""
import io

from PIL import Image
from werkzeug.security import generate_password_hash

from app.auth.db import (
    fetch_user_for_login,
    hash_dav_password,
    insert_user,
    set_dav_password_hash,
)

TOKEN = 'app-password-token-123'


def _png_bytes(color):
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), color).save(buf, format='PNG')
    return buf.getvalue()


def _basic(username, password=TOKEN):
    import base64
    raw = base64.b64encode(f'{username}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


def _account(username, with_token=True):
    insert_user(username, generate_password_hash('password123'))
    uid = fetch_user_for_login(username)[0]
    if with_token:
        set_dav_password_hash(uid, hash_dav_password(TOKEN))
    return uid


def _post(client, data, headers=None, name='pic.png', **fields):
    payload = {'file': (io.BytesIO(data), name)}
    payload.update(fields)
    return client.post('/api/upload', data=payload, headers=headers,
                       content_type='multipart/form-data')


# ── Authentication ────────────────────────────────────────────────────────
def test_rejects_anonymous(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('red'))
    assert resp.status_code == 401
    assert 'Basic' in resp.headers.get('WWW-Authenticate', '')


def test_rejects_wrong_app_password(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot', 'nope'))
    assert resp.status_code == 401


def test_rejects_account_without_app_password(client, app):
    """The login password must not work here — only the app password."""
    _account('Bot', with_token=False)
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot', 'password123'))
    assert resp.status_code == 401


def test_session_cookie_is_not_accepted(client, logged_in, app):
    """The endpoint is CSRF-exempt, which is only safe because it ignores
    ambient browser credentials."""
    resp = _post(client, _png_bytes('red'))
    assert resp.status_code == 401


# ── Upload results ────────────────────────────────────────────────────────
def test_upload_reports_ok_with_filehash(client, app):
    uid = _account('Bot')
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot'), tags='cats')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['uploaded_by'] == 'Bot'
    result = body['results'][0]
    assert result['status'] == 'ok'
    assert result['filename'] == 'pic.png'
    assert len(result['filehash']) == 64

    from app.media.db import get_media_by_hash
    row = get_media_by_hash(result['filehash'])
    assert row[4] == uid
    assert 'cats' in row[3]


def test_unsupported_type_is_an_error_not_a_duplicate(client, app):
    _account('Bot')
    resp = _post(client, b'not an image', headers=_basic('Bot'), name='notes.txt')
    result = resp.get_json()['results'][0]
    assert result['status'] == 'error'
    assert result['detail'] == 'unsupported file type'
    assert result['filehash'] is None


def test_missing_file_is_a_400(client, app):
    _account('Bot')
    resp = client.post('/api/upload', data={'tags': 'cats'},
                       headers=_basic('Bot'),
                       content_type='multipart/form-data')
    assert resp.status_code == 400


def test_delegated_attribution_applies(client, app):
    _account('Bot')
    target = _account('bob', with_token=False)
    resp = _post(client, _png_bytes('blue'), headers=_basic('Bot'),
                 uploaded_for='bob')
    body = resp.get_json()
    assert body['uploaded_by'] == 'bob'
    from app.media.db import get_media_by_hash
    assert get_media_by_hash(body['results'][0]['filehash'])[4] == target


def test_uploaded_for_ignored_for_undelegated_account(client, app):
    """'alice' is not in DELEGATED_UPLOADERS — ownership stays with her."""
    alice = _account('alice')
    _account('bob', with_token=False)
    resp = _post(client, _png_bytes('green'), headers=_basic('alice'),
                 uploaded_for='bob')
    body = resp.get_json()
    assert body['uploaded_by'] == 'alice'
    from app.media.db import get_media_by_hash
    assert get_media_by_hash(body['results'][0]['filehash'])[4] == alice


def test_private_delegated_upload_belongs_to_the_named_user(client, app):
    """The Discord bot's DM ingest: private, and owned by the sender."""
    _account('Bot')
    bob = _account('bob', with_token=False)
    resp = _post(client, _png_bytes('teal'), headers=_basic('Bot'),
                 uploaded_for='bob', private='1')
    body = resp.get_json()
    assert body['results'][0]['status'] == 'ok'
    assert body['uploaded_by'] == 'bob'
    from app.media.db import get_media_by_hash
    row = get_media_by_hash(body['results'][0]['filehash'])
    assert row[4] == bob and row[5] == 1 and row[1].endswith('.enc')


def test_private_upload_for_an_unknown_user_is_refused(client, app):
    """The usual fallback — unknown name, the uploader keeps it — would
    file someone's private media, encrypted, in the bot's own library."""
    _account('Bot')
    resp = _post(client, _png_bytes('maroon'), headers=_basic('Bot'),
                 uploaded_for='ghost', private='1')
    result = resp.get_json()['results'][0]
    assert result['status'] == 'error'
    assert 'ghost' in result['detail']
    from app.media.db import get_all_media_paths
    assert get_all_media_paths() == []


def test_public_upload_for_an_unknown_user_still_falls_back(client, app):
    """The refusal is for private items only; a public one keeps the old
    "a mapping typo never drops media" behaviour."""
    bot = _account('Bot')
    resp = _post(client, _png_bytes('olive'), headers=_basic('Bot'),
                 uploaded_for='ghost')
    body = resp.get_json()
    assert body['results'][0]['status'] == 'ok'
    from app.media.db import get_media_by_hash
    assert get_media_by_hash(body['results'][0]['filehash'])[4] == bot


# ── Duplicate feedback ────────────────────────────────────────────────────
def test_duplicate_names_the_colliding_item(client, app):
    _account('Bot')
    data = _png_bytes('red')
    first = _post(client, data, headers=_basic('Bot'), tags='cats,funny')
    assert first.get_json()['results'][0]['status'] == 'ok'

    again = _post(client, data, headers=_basic('Bot'), name='copy.png')
    result = again.get_json()['results'][0]
    assert result['status'] == 'duplicate'
    assert result['filehash'] == first.get_json()['results'][0]['filehash']
    dup = result['duplicate_of']
    assert dup['is_private'] is False
    assert dup['uploaded_by'] == 'Bot'
    assert 'cats' in dup['tags'] and 'funny' in dup['tags']
    # The item already indexed keeps the name it came with, not the new one.
    assert dup['filepath'] == first.get_json()['results'][0]['filepath']
    assert dup['filepath'] == 'pic.png'
    assert isinstance(dup['id'], int)


def test_duplicate_of_a_private_item_leaks_nothing(client, app):
    """Re-posting a file that happens to collide with someone's private
    upload must not reveal its tags or its owner in a Discord channel."""
    _account('Bot')
    alice = _account('alice')
    data = _png_bytes('purple')
    _post(client, data, headers=_basic('alice'), tags='secret,diary', private='1')

    resp = _post(client, data, headers=_basic('Bot'))
    result = resp.get_json()['results'][0]
    assert result['status'] == 'duplicate'
    dup = result['duplicate_of']
    assert dup['is_private'] is True
    assert set(dup) == {'id', 'is_private'}
    assert alice  # the owner exists but is deliberately not named


def test_private_flag_encrypts_the_upload(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('orange'), headers=_basic('Bot'), private='1')
    fh = resp.get_json()['results'][0]['filehash']
    from app.media.db import get_media_by_hash
    row = get_media_by_hash(fh)
    assert row[5] == 1
    assert row[1].endswith('.enc')


# ── The automatic type tag ────────────────────────────────────────────────
def _stored_tags(resp):
    from app.media.db import get_media_by_hash
    from app.media.tagging import tag_list
    return tag_list(get_media_by_hash(resp.get_json()['results'][0]['filehash'])[3])


def test_the_type_tag_is_added_when_missing(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('navy'), headers=_basic('Bot'), tags='cats')
    assert _stored_tags(resp) == ['cats', 'image', 'user:Bot']


def test_a_typed_type_tag_is_not_added_twice(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('teal'), headers=_basic('Bot'),
                 tags='image,cats')
    assert _stored_tags(resp) == ['image', 'cats', 'user:Bot']


def test_the_type_tag_check_ignores_case(client, app):
    """Tag search ignores case, so `Image` and `image` would be one tag twice."""
    _account('Bot')
    resp = _post(client, _png_bytes('olive'), headers=_basic('Bot'),
                 tags='Image')
    assert _stored_tags(resp) == ['Image', 'user:Bot']


# ── Sources (repeat links skip what is already here) ──────────────────────
def _known(client, sources, user='Bot'):
    return client.post('/api/sources/known', json={'sources': sources},
                       headers=_basic(user))


def test_an_upload_remembers_its_source(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot'),
                 tags='cats', source='mega:AbCd1234/node0001')
    stored = resp.get_json()['results'][0]['filepath']
    known = _known(client, ['mega:AbCd1234/node0001', 'mega:AbCd1234/other'])
    assert known.status_code == 200
    body = known.get_json()['known']
    assert set(body) == {'mega:AbCd1234/node0001'}
    entry = body['mega:AbCd1234/node0001']
    assert entry['filepath'] == stored and 'cats' in entry['tags']
    assert entry['uploaded_by'] == 'Bot'


def test_a_duplicate_upload_still_records_its_source(client, app):
    """What was indexed before sources existed picks one up the next time
    it comes through, so the time after that is skipped."""
    _account('Bot')
    data = _png_bytes('blue')
    _post(client, data, headers=_basic('Bot'))
    again = _post(client, data, headers=_basic('Bot'), source='bunkr:slug1')
    assert again.get_json()['results'][0]['status'] == 'duplicate'
    assert set(_known(client, ['bunkr:slug1']).get_json()['known']) == {
        'bunkr:slug1'}


def test_per_file_sources_override_the_shared_one(client, app):
    _account('Bot')
    resp = client.post(
        '/api/upload', headers=_basic('Bot'),
        content_type='multipart/form-data',
        data={'file': [(io.BytesIO(_png_bytes('red')), 'a.png'),
                       (io.BytesIO(_png_bytes('green')), 'b.png')],
              'source': 'mega:Folder01/shared', 'source_1': 'mega:Folder01/b'})
    assert [r['status'] for r in resp.get_json()['results']] == ['ok', 'ok']
    known = _known(client, ['mega:Folder01/shared', 'mega:Folder01/b'])
    assert set(known.get_json()['known']) == {'mega:Folder01/shared',
                                              'mega:Folder01/b'}


def test_sources_of_an_undelegated_account_are_ignored(client, app):
    _account('Bot')
    _account('alice')
    _post(client, _png_bytes('red'), headers=_basic('alice'),
          source='bunkr:fromalice')
    assert _known(client, ['bunkr:fromalice']).get_json()['known'] == {}


def test_a_malformed_source_is_not_recorded(client, app):
    """A full URL could carry a MEGA key; only bare source ids are kept."""
    _account('Bot')
    bad = 'https://mega.nz/file/AbCd#secretkey'
    _post(client, _png_bytes('red'), headers=_basic('Bot'), source=bad)
    assert _known(client, [bad]).get_json()['known'] == {}
    from app.db_utils import db_conn
    with db_conn() as conn:
        assert conn.execute(
            "SELECT count(*) FROM media.media_source").fetchone()[0] == 0


def test_sources_are_stored_hashed(client, app):
    _account('Bot')
    _post(client, _png_bytes('red'), headers=_basic('Bot'),
          source='mega:Visible1/node')
    from app.db_utils import db_conn
    with db_conn() as conn:
        (key,) = conn.execute(
            "SELECT source_key FROM media.media_source").fetchone()
    assert 'Visible1' not in key and len(key) == 64


def test_a_known_private_source_leaks_nothing(client, app):
    _account('Bot')
    _account('bob', with_token=False)
    _post(client, _png_bytes('purple'), headers=_basic('Bot'),
          uploaded_for='bob', private='1', source='mega:Secret01/x')
    entry = _known(client, ['mega:Secret01/x']).get_json()['known'][
        'mega:Secret01/x']
    assert set(entry) == {'id', 'is_private'} and entry['is_private'] is True


def test_a_deleted_item_forgets_its_sources(client, app):
    _account('Bot')
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot'),
                 source='bunkr:gone')
    fh = resp.get_json()['results'][0]['filehash']
    from app.db_utils import db_conn
    with db_conn() as conn:
        conn.execute("DELETE FROM media.media WHERE filehash=%s", (fh,))
    assert _known(client, ['bunkr:gone']).get_json()['known'] == {}


def test_a_source_moves_to_the_newest_item(client, app):
    _account('Bot')
    _post(client, _png_bytes('red'), headers=_basic('Bot'), source='bunkr:s')
    second = _post(client, _png_bytes('green'), headers=_basic('Bot'),
                   source='bunkr:s')
    # Both arrived as pic.png; the second one stored as `pic (2).png`.
    entry = _known(client, ['bunkr:s']).get_json()['known']['bunkr:s']
    assert entry['filepath'] == second.get_json()['results'][0]['filepath']
    assert entry['filepath'] == 'pic (2).png'


def test_known_sources_is_for_delegated_accounts_only(client, app):
    _account('alice')
    assert _known(client, ['bunkr:x'], user='alice').status_code == 403
    assert client.post('/api/sources/known',
                       json={'sources': []}).status_code == 401


def test_known_sources_validates_its_input(client, app):
    _account('Bot')
    resp = client.post('/api/sources/known', json={'sources': 'bunkr:x'},
                       headers=_basic('Bot'))
    assert resp.status_code == 400
    too_many = [f'bunkr:{i}' for i in range(501)]
    assert _known(client, too_many).status_code == 400
    assert _known(client, ['', 'no colon', 42]).get_json()['known'] == {}


def test_a_failure_to_record_a_source_does_not_fail_the_upload(
        client, app, monkeypatch):
    _account('Bot')
    import app.media.routes as routes

    def boom(*a):
        raise RuntimeError('db hiccup')
    monkeypatch.setattr(routes, 'record_source', boom)
    resp = _post(client, _png_bytes('red'), headers=_basic('Bot'),
                 source='bunkr:ok')
    assert resp.get_json()['results'][0]['status'] == 'ok'
