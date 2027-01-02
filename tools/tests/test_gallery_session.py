import asyncio
import json
import subprocess

import pytest

from sitekit import gallery_session as S
from sitekit.listing import Problem


@pytest.fixture
def site(tmp_path):
    root = tmp_path / 'site'
    (root / 'data').mkdir(parents=True)
    (root / 'gallery').mkdir()
    items = [{'id': f'p{n}', 'sha': f'sha{n}', 'kind': 'image', 'w': 4, 'h': 3, 'src': f'gallery/p{n}.webp',
              'poster': f'gallery/p{n}.thumb.webp'} for n in range(3, 0, -1)]
    for it in items:
        for k in ('src', 'poster'):
            (root / it[k]).write_text('x')
    albums = [{'id': 'trip', 'title': 'Trip', 'items': ['p1', 'p2']}]
    (root / 'data' / 'gallery.json').write_text(json.dumps({'base': '', 'albums': albums, 'items': items}))
    for args in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'], ['add', '.'], ['commit', '-qm', 'start']):
        subprocess.run(['git', '-C', str(root), *args], check=True)
    return root


@pytest.fixture
def fake_encode(monkeypatch):
    """encode() without ffmpeg: writes the web copy and poster and fills in what the real one does."""
    async def encode(site, src, item, masters):
        if src.name.startswith('bad'):
            raise RuntimeError('ffmpeg: invalid data')
        item |= {'kind': 'image', 'src': f'gallery/{item["id"]}.webp', 'poster': f'gallery/{item["id"]}.thumb.webp', 'w': 8, 'h': 6}
        for k in ('src', 'poster'):
            (site / item[k]).write_text('y')
        return item
    monkeypatch.setattr(S, 'encode', encode)


def data(site):
    return json.loads((site / 'data' / 'gallery.json').read_text())


def files(tmp_path, *names):
    out = []
    for n in names:
        (tmp_path / n).write_bytes(n.encode())
        out.append(tmp_path / n)
    return out


def test_queue_places_and_dedupes(site, tmp_path):
    s = S.Session(site)
    a, b = files(tmp_path, 'new shot.jpg', 'p1.jpg')
    id_, new = s.queue(a)
    assert (id_, new) == ('new-shot', True) and s.is_pending(id_) and s.source_of(id_) == a
    assert s.queue(a) == ('new-shot', False)                        # the same content again is the same image
    assert s.queue(b)[0] == f'p1-{S.file_sha(b)[:6]}'               # a name that is taken gets the content hash
    trip = s.album('trip')
    s.place(trip, ['new-shot'], before='p2')
    assert trip['items'] == ['p1', 'new-shot', 'p2']
    s.place(trip, ['p1'])                                           # already there: moves to the end
    assert trip['items'] == ['new-shot', 'p2', 'p1']
    assert s.dirty and 'add 2 images' in s.changes()
    s.take_out(trip, ['new-shot'])                                  # a queued image in no album leaves the queue
    assert not s.is_pending('new-shot') and s.is_pending(f'p1-{S.file_sha(b)[:6]}')


def test_fields_keep_order_and_validate(site):
    s = S.Session(site)
    item = s.item('p1')
    s.set_fields(item, [('title', 'Dawn'), ('date', '2021-06'), ('mood', 'calm'), ('caption', '')])
    assert [k for k, _ in s.fields(item)] == ['title', 'date', 'mood']       # empty values are dropped
    assert list(item)[:2] == ['id', 'sha']                                    # sitekit's own keys stay first
    s.set_fields(item, [('mood', 'calm'), ('title', 'Dawn')])
    assert [k for k, _ in s.fields(item)] == ['mood', 'title'] and 'date' not in item
    for bad in ([('date', 'June')], [('src', 'x')], [('a', '1'), ('a', '2')]):
        with pytest.raises(Problem):
            s.set_fields(item, bad)
    assert S.known_fields(item) == ['caption', 'alt', 'date', 'location', 'projects', 'hidden']


def test_albums(site):
    s = S.Session(site)
    a = s.new_album('Summer Trip', 'by the *sea*')
    assert (a['id'], a['title'], a['description']) == ('summer-trip', 'Summer Trip', 'by the *sea*')
    for taken in ('trip', 'p1', 'all'):
        with pytest.raises(Problem):
            s.new_album(taken)
    s.move_album('summer-trip', 'trip')
    assert [x['id'] for x in s.albums] == ['summer-trip', 'trip']
    s.rename_album(a, 'Lisbon')
    assert a['id'] == 'lisbon'
    with pytest.raises(Problem):
        s.set_album(a, {'date': 'soon'})
    s.delete_album(s.album('trip'))
    assert [x['id'] for x in s.albums] == ['lisbon'] and s.item('p1')     # images stay


def test_save_encodes_writes_and_commits(site, tmp_path, fake_encode):
    s = S.Session(site)
    [f] = files(tmp_path, 'beach.png')
    id_, _ = s.queue(f)
    s.pending[id_]['title'] = 'Beach'
    s.place(s.album('trip'), [id_])
    s.delete(['p3'])
    seen = []
    out = asyncio.run(s.save(lambda d, t, n: seen.append((d, t))))
    assert seen[-1] == (1, 1) and 'committed' in out
    d = data(site)
    beach = next(i for i in d['items'] if i['id'] == 'beach')
    assert d['items'][0]['id'] == 'beach' and beach['title'] == 'Beach' and beach['sha'] == S.file_sha(f) and beach['added']
    assert d['albums'][0]['items'] == ['p1', 'p2', 'beach'] and d['albums'][0]['updated']
    assert 'p3' not in [i['id'] for i in d['items']] and not (site / 'gallery/p3.webp').exists()
    assert not s.dirty and not s.pending
    log = subprocess.run(['git', '-C', str(site), 'log', '-1', '--name-status', '--format=%s'], capture_output=True, text=True).stdout
    assert log.startswith('gallery: ') and 'gallery/beach.webp' in log and 'gallery/p3.webp' in log
    assert subprocess.run(['git', '-C', str(site), 'status', '--porcelain'], capture_output=True, text=True).stdout == ''


def test_failed_encodes_stay_queued_and_nothing_is_written(site, tmp_path, fake_encode):
    s = S.Session(site)
    good, bad = files(tmp_path, 'good.png', 'bad.png')
    trip = s.album('trip')
    s.place(trip, [s.queue(good)[0], s.queue(bad)[0]])
    before = (site / 'data' / 'gallery.json').read_text()
    with pytest.raises(Problem, match='bad.png'):
        asyncio.run(s.save())
    assert (site / 'data' / 'gallery.json').read_text() == before
    assert s.is_pending('bad') and not s.is_pending('good') and s.item('good')['src'] == 'gallery/good.webp'
    s.take_out(trip, ['bad'])
    asyncio.run(s.save())
    assert data(site)['albums'][0]['items'] == ['p1', 'p2', 'good']


def test_conflict_when_the_file_changed(site):
    s = S.Session(site)
    s.set_fields(s.item('p1'), [('title', 'Mine')])
    (site / 'data' / 'gallery.json').write_text((site / 'data' / 'gallery.json').read_text().replace('Trip', 'Theirs'))
    with pytest.raises(S.Conflict):
        asyncio.run(s.save())
    asyncio.run(s.save(force=True))
    assert next(i for i in data(site)['items'] if i['id'] == 'p1')['title'] == 'Mine'


def test_publish_needs_a_save(site):
    s = S.Session(site)
    s.new_album('x')
    with pytest.raises(Problem, match='save first'):
        asyncio.run(s.publish())


def test_media_files_and_prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(S, 'STATE', tmp_path / 'state.json')
    d = tmp_path / 'pics'
    d.mkdir()
    for n in ('a10.jpg', 'a2.jpg', 'notes.txt'):
        (d / n).write_text('x')
    assert [p.name for p in S.media_files([d, d / 'a2.jpg', tmp_path / 'missing.jpg'])] == ['a2.jpg', 'a10.jpg']
    assert S.last_album() is None
    S.remember('trip')
    S.set_pref('view', 'rows')
    assert S.last_album() == 'trip' and S.pref('view') == 'rows'


def test_site_files_come_from_git_in_a_sparse_blobless_checkout(site, tmp_path):
    """Pulse's checkout is data/ only and blobless: posters and images are fetched (in one batch) and cached."""
    def git(*a, cwd=None):
        subprocess.run(['git', *a], check=True, cwd=cwd, capture_output=True)
    (site / 'gallery' / 'p1.thumb.webp').write_bytes(b'\x00poster\nbytes\x00')
    git('-C', str(site), 'commit', '-qam', 'binary poster')
    for k, v in (('uploadpack.allowFilter', 'true'), ('uploadpack.allowAnySHA1InWant', 'true')):
        git('-C', str(site), 'config', k, v)
    sparse = tmp_path / 'pulse-site'
    git('clone', '-q', '--filter=blob:none', '--sparse', f'file://{site}', str(sparse))
    git('-C', str(sparse), 'sparse-checkout', 'set', 'data')
    assert not (sparse / 'gallery').exists()

    files = S.SiteFiles(sparse, tmp_path / 'blobs')
    asyncio.run(files.prefetch(['gallery/p1.thumb.webp', 'gallery/p2.thumb.webp', 'gallery/nope.webp']))
    assert len(list((tmp_path / 'blobs').iterdir())) == 2
    got = asyncio.run(files.get(sparse / 'gallery' / 'p1.thumb.webp'))
    assert got.read_bytes() == b'\x00poster\nbytes\x00' and got.suffix == '.webp'
    assert asyncio.run(files.get(sparse / 'gallery' / 'p3.webp')).read_text() == 'x'      # fetched on its own
    assert asyncio.run(files.get(sparse / 'gallery' / 'nope.webp')) is None
    assert asyncio.run(files.get(sparse / 'data' / 'gallery.json')) == sparse / 'data' / 'gallery.json'
    assert not (sparse / 'gallery').exists()                                                # the checkout stays sparse
