"""CSS and JavaScript: a URL that follows the content, cached for good, and
gzipped. Before, every page view downloaded all of it again."""
import gzip
import os
import re

import pytest

from app import IMMUTABLE_CACHE, REVALIDATE_CACHE, static_files

GZ = {'Accept-Encoding': 'gzip, br'}


def _links(client):
    page = client.get('/login').get_data(as_text=True)
    return re.findall(r'(?:href|src)="(/static/[^"]+)"', page)


def test_pages_link_static_files_by_version(client):
    links = _links(client)
    assert any('.css?v=' in url for url in links)
    for url in links:
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert resp.headers['Cache-Control'] == IMMUTABLE_CACHE, url


@pytest.mark.parametrize('query', ['', '?v=0123456789ab'])
def test_any_other_static_url_is_revalidated(client, query):
    """The current content under an old version must not stick."""
    resp = client.get('/static/js/feed.js' + query)
    assert resp.headers['Cache-Control'] == REVALIDATE_CACHE
    again = client.get('/static/js/feed.js' + query,
                       headers={'If-None-Match': resp.headers['ETag']})
    assert again.status_code == 304
    assert again.headers['Cache-Control'] == REVALIDATE_CACHE


def test_text_is_gzipped_for_browsers_that_take_it(app, client):
    with open(os.path.join(app.static_folder, 'js', 'feed.js'), 'rb') as fh:
        source = fh.read()
    plain = client.get('/static/js/feed.js')
    packed = client.get('/static/js/feed.js', headers=GZ)
    assert plain.data == source and 'Content-Encoding' not in plain.headers
    assert packed.headers['Content-Encoding'] == 'gzip'
    assert gzip.decompress(packed.data) == source
    assert len(packed.data) < len(source) / 2
    assert packed.headers['Content-Length'] == str(len(packed.data))
    assert packed.headers['Content-Type'] == plain.headers['Content-Type']
    for resp in (plain, packed):
        assert 'Accept-Encoding' in resp.headers['Vary']
    again = client.get('/static/js/feed.js', headers={
        **GZ, 'If-None-Match': packed.headers['ETag']})
    assert again.status_code == 304 and not again.data


def test_what_must_not_be_gzipped(client):
    part = client.get('/static/js/feed.js', headers={**GZ, 'Range': 'bytes=0-9'})
    assert part.status_code == 206 and len(part.data) == 10
    icon = client.get('/static/icons/icon-192.png', headers=GZ)
    assert icon.data.startswith(b'\x89PNG')
    assert client.get('/static/js/missing.js', headers=GZ).status_code == 404
    head = client.head('/static/js/feed.js', headers=GZ)
    assert head.status_code == 200 and head.data == b''


def test_a_changed_file_gets_a_new_version(tmp_path):
    path = tmp_path / 'a.css'
    path.write_text('one')
    first = static_files._load(str(tmp_path), 'a.css')
    path.write_text('three')
    second = static_files._load(str(tmp_path), 'a.css')
    assert first[0] != second[0] and gzip.decompress(second[1]) == b'three'


def test_only_files_inside_the_static_folder_are_read(tmp_path):
    (tmp_path / 'static').mkdir()
    (tmp_path / 'secret.js').write_text('x')
    assert static_files._load(str(tmp_path / 'static'), '../secret.js') is None
