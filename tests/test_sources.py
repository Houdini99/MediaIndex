"""Source ids: the link-level names the index remembers fetched files by,
so a link pasted again skips what came in the first time."""
import pytest

from bots_common.sources import source_id

KEY = 'k' * 22
FILE_KEY = 'a' * 43


@pytest.mark.parametrize('url, expected', [
    ('https://mega.nz/file/AbCd1234#' + FILE_KEY, 'mega:AbCd1234'),
    ('https://mega.nz/file/AbCd1234', 'mega:AbCd1234'),
    (f'https://mega.nz/folder/Fold1234#{KEY}/file/Node5678',
     'mega:Fold1234/Node5678'),
    # what mega.read() hands out for a folder's file
    (f'https://mega.co.nz/#!Node5678!{FILE_KEY}!Fold1234',
     'mega:Fold1234/Node5678'),
    ('https://bunkr.si/f/abc-DEF', 'bunkr:abc-DEF'),
    ('https://bunkr.cr/v/abc-DEF/', 'bunkr:abc-DEF'),
    ('https://get.bunkrr.su/file/12345', 'bunkr:file/12345'),
    ('https://filester.gg/d/XyZ_1', 'filester:XyZ_1'),
])
def test_a_fixed_file_link_has_a_source_id(url, expected):
    assert source_id(url) == expected


@pytest.mark.parametrize('url', [
    f'https://mega.nz/folder/Fold1234#{KEY}',              # a whole folder
    f'https://mega.nz/folder/Fold1234#{KEY}/folder/Sub1',  # a sub-folder
    'https://bunkr.si/a/album1',
    'https://www.youtube.com/watch?v=abc',
    'https://cdn.example.com/pic.jpg',
    'not a link',
    None,
])
def test_anything_else_has_none(url):
    assert source_id(url) is None


def test_the_same_file_has_one_id_however_the_link_is_written():
    """Same MEGA file, with and without its key; same Bunkr file on two of
    its domains."""
    assert source_id('https://mega.nz/file/AbCd1234') == source_id(
        'https://mega.nz/file/AbCd1234#' + FILE_KEY)
    assert source_id('https://bunkr.si/f/x1') == source_id(
        'https://bunkr.ru/f/x1')


def test_a_source_id_never_carries_a_mega_key():
    url = f'https://mega.co.nz/#!Node5678!{FILE_KEY}!Fold1234'
    assert FILE_KEY not in source_id(url)


def test_every_source_id_passes_the_index_check():
    """The index refuses anything outside its pattern (app/media/routes)."""
    from app.media.routes import _SOURCE_RE as pattern
    for url in ('https://mega.nz/file/AbCd-_12', 'https://bunkr.si/f/a.b~c',
                'https://bunkr.si/file/9', 'https://filester.me/d/Q_-1'):
        assert pattern.fullmatch(source_id(url)), url
