import asyncio
import json
import shutil
import subprocess

import pytest

from sitekit import gallery as G
from sitekit import videos as V
from sitekit.listing import Problem, Where, move, parse, render, select, where

IDS = ['a', 'b', 'c', 'd', 'e']


@pytest.mark.parametrize('refs, want', [
    (['c'], ['c']), (['#2'], ['b']), (['#-1'], ['e']), (['#2-#4'], ['b', 'c', 'd']), (['#4-2'], ['b', 'c', 'd']),
    (['[ab]', 'e', 'a'], ['a', 'b', 'e']),
])
def test_select(refs, want):
    assert select(refs, IDS) == want


def test_select_misses_and_resolvers():
    with pytest.raises(Problem, match="no item matches 'z'"):
        select(['z'], IDS)
    with pytest.raises(Problem):
        select(['#9'], IDS)
    assert select(['odd:x'], IDS, {'odd': lambda _: ['a', 'c']}) == ['a', 'c']


@pytest.mark.parametrize('moving, to, want', [
    (['c'], 'first', 'cabde'), (['c'], 'last', 'abdec'), (['d'], 'up 2', 'adbce'), (['b'], 'down', 'acbde'),
    (['b'], 'down 99', 'acdeb'), (['e'], 'to 2', 'aebcd'), (['a', 'b'], 'after d', 'cdabe'), (['e', 'a'], 'before c', 'baecd'),
])
def test_move(moving, to, want):
    assert ''.join(move(IDS, moving, where(to))) == want


def test_where_rejects_nonsense():
    for bad in ('sideways', 'first 2', 'to', 'up x', 'before'):
        with pytest.raises(Problem):
            where(bad)
    with pytest.raises(Problem):
        move(IDS, ['a'], Where('after', 'a'))


def test_front_matter_round_trip():
    text = render({'title': 'A "quoted" title', 'featured': True, 'cover': ['x', 'y'], 'date': ''}, 'Some *story*.', {'date': 'YYYY'})
    fields, body = parse(text)
    assert fields == {'title': 'A "quoted" title', 'featured': True, 'cover': ['x', 'y'], 'date': ''}
    assert body == 'Some *story*.'
    with pytest.raises(Problem):
        parse('no fields here')


@pytest.fixture
def site(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'gallery').mkdir()
    items = [{'id': f'p{n}', 'kind': 'image' if n % 2 else 'loop', 'w': 4, 'h': 3, 'src': f'gallery/p{n}.webp', 'poster': f'gallery/p{n}.thumb.webp'}
             for n in range(5, 0, -1)]
    for it in items:
        for k in ('src', 'poster'):
            (tmp_path / it[k]).write_text('x')
    (tmp_path / 'data' / 'gallery.json').write_text(json.dumps({'base': '', 'items': items}))
    return tmp_path


def reload(site):
    return json.loads((site / 'data' / 'gallery.json').read_text())


def test_albums_hold_images_in_order(site):
    g = G.Gallery(site)
    g.create('Summer Trip', ['kind:still'], {'subtitle': 'June', 'date': '2021-06'})
    g.create('loops', ['kind:loop'], at=where('first'))
    data = reload(site)
    assert [a['id'] for a in data['albums']] == ['loops', 'summer-trip']
    trip = data['albums'][1]
    assert trip['items'] == ['p5', 'p3', 'p1'] and trip['title'] == 'Summer Trip' and trip['date'] == '2021-06'
    g.move_images(['p1'], where('first'), 'summer-trip')
    g.attach('summer-trip', ['p2'], where('after p1'))
    assert reload(site)['albums'][1]['items'] == ['p1', 'p2', 'p5', 'p3']
    g.remove(['#2'], 'summer-trip')                      # a position counts within the album
    assert reload(site)['albums'][1]['items'] == ['p1', 'p5', 'p3']
    assert (site / 'gallery' / 'p2.webp').exists()       # taking it out of an album keeps the image


def test_delete_cleans_albums_files_and_covers(site):
    g = G.Gallery(site)
    g.create('trip', ['p1', 'p2', 'p3'])
    g.set_cover('trip', ['p2', 'p3'])
    g.set_cover('trip', ['p2'], thumb=True)
    g.remove(['p2'])
    a = reload(site)['albums'][0]
    assert a['items'] == ['p1', 'p3'] and a['cover'] == ['p3'] and 'thumb' not in a
    assert not (site / 'gallery' / 'p2.webp').exists()
    g.set_cover('trip', ['collage'])
    assert 'cover' not in reload(site)['albums'][0]


def test_purge_deletes_only_unshared_images(site):
    g = G.Gallery(site)
    g.create('one', ['p1', 'p2'])
    g.create('two', ['p2'])
    g.delete(['one'], purge=True)
    data = reload(site)
    assert [a['id'] for a in data['albums']] == ['two']
    assert sorted(i['id'] for i in data['items']) == ['p2', 'p3', 'p4', 'p5']


def test_rename_follows_files_and_albums(site):
    g = G.Gallery(site)
    g.create('trip', ['p1'])
    g.set_cover('trip', ['p1'], thumb=True)
    g.rename_image('p1', 'Sunset Beach')
    data = reload(site)
    it = next(i for i in data['items'] if i['id'] == 'sunset-beach')
    assert it['src'] == 'gallery/sunset-beach.webp' and (site / it['src']).exists()
    assert data['albums'][0]['items'] == ['sunset-beach'] and data['albums'][0]['thumb'] == 'sunset-beach'


def test_fields_flags_and_mistakes(site):
    g = G.Gallery(site)
    g.edit_image('p1', {'title': 'Dawn', 'caption': 'At *six*', 'location': 'Lisbon'})
    g.edit_image('p1', {'location': ''})                 # an empty value clears a field
    it = next(i for i in reload(site)['items'] if i['id'] == 'p1')
    assert it['title'] == 'Dawn' and 'location' not in it
    g.set_hidden(['is:shown'], True)
    assert all(i.get('hidden') for i in reload(site)['items'])
    with pytest.raises(Problem):
        g.edit_image('p1', {'date': 'June'})
    with pytest.raises(Problem):
        g.create('all')
    with pytest.raises(Problem):
        g.create('p1')
    g.create('trip')
    with pytest.raises(Problem):
        g.set_cover('trip', ['p1', 'p2'], thumb=True)


def test_project_links(site):
    (site / 'data' / 'projects.json').write_text(json.dumps({'projects': [{'id': 'riso', 'title': 'Riso', 'repos': ['me/riso']}], 'ignore': ['me/junk']}))
    (site / 'data' / 'github.json').write_text(json.dumps({'repos': {'me/riso': {}, 'me/junk': {}, 'me/tool': {}}}))
    assert [p['id'] for p in G.project_catalog(site)] == ['riso', 'me/tool']
    g = G.Gallery(site)
    g.edit_image('p1', {'projects': ['riso', ' me/tool ', 'riso', '']})
    g.create('trip', ['p1'], {'projects': ['riso']})
    data = reload(site)
    assert next(i for i in data['items'] if i['id'] == 'p1')['projects'] == ['riso', 'me/tool']
    assert data['albums'][0]['projects'] == ['riso']
    with pytest.raises(Problem, match="no project 'me/junk'"):
        g.edit_album('trip', {'projects': ['me/junk']})
    g.edit_image('p1', {'projects': ['']})               # --project '' clears the list
    assert 'projects' not in next(i for i in reload(site)['items'] if i['id'] == 'p1')


def test_exif_date(tmp_path):
    # A minimal big-endian EXIF block: IFD0 points at an Exif IFD holding DateTimeOriginal.
    import struct
    stamp = b'2019:07:04 10:00:00\0'
    tiff = b'MM\0*' + struct.pack('>I', 8)
    tiff += struct.pack('>H', 1) + struct.pack('>HHII', 0x8769, 4, 1, 26) + struct.pack('>I', 0)
    tiff += struct.pack('>H', 1) + struct.pack('>HHII', 0x9003, 2, len(stamp), 44) + struct.pack('>I', 0)
    tiff += stamp
    app1 = b'Exif\0\0' + tiff
    (tmp_path / 'a.jpg').write_bytes(b'\xff\xd8\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1 + b'\xff\xd9')
    assert G.exif_date(tmp_path / 'a.jpg') == '2019-07-04'
    (tmp_path / 'b.jpg').write_bytes(b'not a jpeg')
    assert G.exif_date(tmp_path / 'b.jpg') is None


def test_youtube_links_are_turned_away(site):
    with pytest.raises(Problem, match='sitekit video add'):
        asyncio.run(G.Gallery(site).add(['https://youtu.be/dQw4w9WgXcQ']))


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')
def test_add_encodes_and_files_into_albums(site, tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    for n, colour in ((1, 'red'), (2, 'blue')):
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'color={colour}:s=300x200', '-frames:v', '1', str(src / f'shot{n}.png')], check=True)
    g = G.Gallery(site)
    g.create('trip')
    asyncio.run(g.add([str(src)], to=['trip'], fields={'location': 'Porto'}))
    data = reload(site)
    assert [i['id'] for i in data['items'][:2]] == ['shot2', 'shot1']        # newest first in the gallery
    assert data['albums'][0]['items'] == ['shot1', 'shot2']                  # in name order in the album
    shot = data['items'][1]
    assert (shot['kind'], shot['w'], shot['h'], shot['location']) == ('image', 300, 200, 'Porto')
    assert (site / shot['src']).exists() and (site / shot['poster']).exists()
    out = asyncio.run(G.Gallery(site).add([str(src / 'shot1.png')], to=['trip']))
    assert 'already in the gallery as shot1' in out[0]


@pytest.fixture
def offline(monkeypatch):
    async def lookup(vid):
        return {'title': f'Video {vid}', 'date': '2024-03-0' + vid[-1], 'poster': f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'}
    monkeypatch.setattr(V, 'lookup', lookup)


def feed_ids(site):
    return {e['id'] for p in (site / 'data' / 'feed').glob('2*.json') for e in json.loads(p.read_text())['entries']}


def test_videos_and_their_feed_entries(site, offline):
    v = V.Videos(site)
    asyncio.run(v.add(['https://youtu.be/aaaaaaaaaa1', 'bbbbbbbbbb2'], {'tags': ['art']}))
    asyncio.run(v.add(['ccccccccc3c'], {}, feed=False))
    assert feed_ids(site) == {'video:aaaaaaaaaa1', 'video:bbbbbbbbbb2'}
    v.flag(['bbbbbbbbbb2'], 'hidden', True)
    assert feed_ids(site) == {'video:aaaaaaaaaa1'}
    v.edit('ccccccccc3c', {'nofeed': False})
    assert 'video:ccccccccc3c' in feed_ids(site)
    v.sort()
    assert [x['id'] for x in json.loads((site / 'data' / 'videos.json').read_text())['items']] == ['ccccccccc3c', 'bbbbbbbbbb2', 'aaaaaaaaaa1']
    v.remove(['https://www.youtube.com/watch?v=aaaaaaaaaa1'])
    assert feed_ids(site) == {'video:ccccccccc3c'}
    assert 'data/videos.json' in v.touched and any(p.startswith('data/feed/') for p in v.touched)
