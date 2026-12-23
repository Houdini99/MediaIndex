"""Infinite scroll asks for "what follows item N", bulk actions never skip
items silently, and input the database can't store is the client's error."""
import pytest

from app.config import Config
from app.db_utils import db_conn
from app.request_parsing import MAX_IDS

XHR = {'X-Requested-With': 'XMLHttpRequest'}


@pytest.fixture()
def library(logged_in):
    def add(n):
        with db_conn() as conn:
            start = conn.execute('SELECT COUNT(*) FROM media.media').fetchone()[0]
            return [conn.execute(
                "INSERT INTO media.media (filepath, thumb, tags, filehash, "
                "uploaded_by, ftype) VALUES (%s,%s,'t',%s,%s,'image') RETURNING id",
                (f'f{i}.png', f't{i}.png', f'hash{i}', logged_in)).fetchone()[0]
                for i in range(start, start + n)]
    return add


def _walk(client, between=lambda page: None, **params):
    """Scroll through the whole gallery; returns the ids in order."""
    query = '&'.join(f'{k}={v}' for k, v in params.items())
    media = client.get(f'/api/media?{query}').get_json()['media']
    seen, more = [m['id'] for m in media], True
    while more:
        between(media)
        data = client.get(f'/api/media?{query}&after={seen[-1]}').get_json()
        media, more = data['media'], data['has_more']
        assert len(media) <= Config.PAGE_SIZE
        seen += [m['id'] for m in media]
    return seen


SORTS = [{'sort': 'newest'}, {'sort': 'oldest'},
         {'sort': 'random', 'sort_seed': 2**31 - 1}]


@pytest.mark.parametrize('params', SORTS)
@pytest.mark.parametrize('n', [2 * Config.PAGE_SIZE, 2 * Config.PAGE_SIZE + 7])
def test_scrolling_shows_everything_once_in_page_order(client, library, params, n):
    ids = library(n)
    seen = _walk(client, **params)
    assert sorted(seen) == ids
    query = '&'.join(f'{k}={v}' for k, v in params.items())
    paged = [m['id'] for page in (1, 2, 3) for m in client.get(
        f'/api/media?{query}&page={page}').get_json()['media']]
    assert seen == paged


@pytest.mark.parametrize('params', SORTS)
def test_deleting_while_scrolling_skips_nothing(client, library, params):
    """The last item of the page included: the next page follows it still."""
    ids = library(100)

    def delete_some(media):
        for m in media[:3] + media[-1:]:
            assert client.post(f"/delete/{m['id']}", headers=XHR).status_code == 200
    assert sorted(_walk(client, delete_some, **params)) == ids


def test_an_upload_while_scrolling_repeats_nothing(client, library):
    ids = library(100)
    seen = _walk(client, lambda media: library(2), sort='newest')
    assert seen == ids[::-1]


@pytest.mark.parametrize('after', [-5, 0, 'x', 10**30])
def test_an_odd_after_is_no_error(client, library, after):
    library(3)
    for sort in ('newest', 'oldest', 'random'):
        resp = client.get(f'/api/media?sort={sort}&sort_seed=1&after={after}')
        assert resp.status_code == 200


# ── Bulk actions ───────────────────────────────────────────────────────────
@pytest.mark.parametrize('path, extra', [
    ('/delete-bulk', {}), ('/edit-bulk', {'add': 'x', 'remove': ''}),
    ('/privacy-bulk', {'private': True})])
def test_too_many_ids_are_refused_not_cut(client, logged_in, path, extra):
    resp = client.post(path, json={'ids': list(range(1, MAX_IDS + 2)), **extra})
    assert resp.status_code == 400
    assert str(MAX_IDS) in resp.get_json()['error']


def test_a_selection_sent_in_parts_flashes_one_total(client, library):
    ids = library(5)
    client.post('/edit-bulk', json={'ids': ids[:3], 'add': 'x', 'more': True})
    assert b'Tags updated' not in client.get('/').data
    client.post('/edit-bulk', json={'ids': ids[3:], 'add': 'x', 'more': False,
                                    'ok_before': 3, 'failed_before': 1})
    page = client.get('/').get_data(as_text=True)
    assert 'Tags updated on 5 files.' in page
    assert '1 file could not be updated.' in page


# ── Input PostgreSQL cannot store ──────────────────────────────────────────
@pytest.mark.parametrize('path', [
    '/?search=%00', '/api/media?search=a%00b', '/api/feed?include_tags=%00',
    '/api/feed?exclude_tags=x%00'])
def test_a_nul_in_a_search_is_ignored(client, logged_in, path):
    assert client.get(path).status_code == 200


def test_a_nul_elsewhere_is_a_bad_request(client, user):
    resp = client.post('/login', data={'username': 'a\0b', 'password': 'x'})
    assert resp.status_code == 400


def test_an_id_beyond_bigint_is_no_server_error(client, logged_in):
    assert client.get(f'/mediadata/{10**30}').status_code in (400, 404)


# ── Login ──────────────────────────────────────────────────────────────────
def test_an_unknown_name_costs_a_password_check_too(client, user, monkeypatch):
    """Otherwise the time to the answer tells which names exist."""
    import app.auth.routes as routes
    checked = []
    monkeypatch.setattr(routes, 'check_password_hash',
                        lambda h, p: checked.append(h) or True)
    client.post('/login', data={'username': 'nobody', 'password': 'x'})
    assert len(checked) == 1
    assert client.get('/').status_code == 302, 'logged in as nobody'
