"""The gallery editor's model, without any GUI: a Gallery edited in memory, files queued to be encoded into it, and
one save that encodes the queue, writes data/gallery.json and commits it all.

Edits change the Gallery's dicts in place and nothing touches disk until save(). A file dropped into an album gets a
provisional id at once and sits in `pending` until then, so it can be placed, ordered and described like any other
image. A pending image that is taken out of its last album is dropped from the queue. Images deleted from the gallery
keep their web copies until the save, so closing without saving loses nothing.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path

from . import gitremote, mirror
from .common import digest, expand, now, read_json, slug, write_json
from .gallery import (DATE, IMAGE_FIELDS, MEDIA, Gallery, assign, check_album_id, check_date, encode, ffmpeg, file_sha,
                      fit, natural)
from .listing import Problem

# Keys sitekit writes itself; everything else on an image is a field you edit, in the order you put it.
SYSTEM = ('id', 'sha', 'kind', 'w', 'h', 'src', 'poster', 'full', 'duration', 'added')
ALBUM_TEXT = ('title', 'subtitle', 'description', 'date', 'location')
STATE = expand('~/.local/state/sitekit/gallery-gui.json')
THUMBS = expand('~/.cache/sitekit/thumbs')


class Conflict(Problem):
    """data/gallery.json changed on disk since the editor read it."""


# ---- small state kept between runs ----

def pref(key: str, default=None):
    try:
        return (read_json(STATE, {}) or {}).get(key, default)
    except (OSError, ValueError):
        return default


def set_pref(key: str, value) -> None:
    try:
        state = read_json(STATE, {}) or {}
    except (OSError, ValueError):
        state = {}
    write_json(STATE, {**state, key: value})


def last_album() -> str | None:
    """The album the send wizard or editor last filed images into, offered first next time."""
    return pref('album')


def remember(album: str) -> None:
    set_pref('album', album)


async def thumbnail(path: Path, height: int = 240) -> Path | None:
    """A small WebP of a local file's first frame, cached by path, size and time; None if ffmpeg can't read it."""
    try:
        st = path.stat()
    except OSError:
        return None
    out = THUMBS / f'{digest(path.resolve(), st.st_size, st.st_mtime_ns, height)}.webp'
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        await ffmpeg('-i', str(path), '-vf', fit(height), '-frames:v', '1', '-c:v', 'libwebp', '-quality', '75', str(out))
    except RuntimeError:
        return None
    return out if out.exists() else None


def media_files(paths: Iterable[str | Path]) -> list[Path]:
    """Files to offer: folders are searched for media, in natural order; other files are kept if they look like media."""
    out = []
    for p in map(expand, paths):
        if p.is_dir():
            out += sorted((f for f in p.rglob('*') if f.suffix.lower() in MEDIA and f.is_file()), key=lambda f: natural(f.name))
        elif p.is_file() and p.suffix.lower() in MEDIA:
            out.append(p.resolve())
    return list(dict.fromkeys(out))


# ---- the session ----

class Session:
    def __init__(self, site: Path, media: dict | None = None):
        self.site, self.media = site, media or {}
        self.load()

    def load(self) -> None:
        masters = expand(self.media['masters']) if self.media.get('masters') else None
        self.g = Gallery(self.site, self.media.get('base', ''), masters)
        self.pending: dict[str, dict] = {}      # provisional id → item dict, not yet encoded
        self.sources: dict[str, Path] = {}      # provisional id → the file it comes from
        self.deleted: list[dict] = []           # items whose web copies go at the next save
        self.mark()

    def mark(self) -> None:
        self.disk = self.g.path.read_text() if self.g.path.exists() else ''
        self.saved = {'albums': {a['id']: json.dumps(a, sort_keys=True) for a in self.g.albums},
                      'order': [a['id'] for a in self.g.albums], 'items': {i['id']: json.dumps(i, sort_keys=True) for i in self.g.items},
                      'item_order': self.g.ids}

    # -- lookup --

    @property
    def albums(self) -> list[dict]:
        return self.g.albums

    def album(self, id_: str) -> dict:
        return next(a for a in self.g.albums if a['id'] == id_)

    def item(self, id_: str) -> dict | None:
        return self.pending.get(id_) or next((i for i in self.g.items if i['id'] == id_), None)

    def is_pending(self, id_: str) -> bool:
        return id_ in self.pending

    def all_ids(self) -> list[str]:
        """Every image, pending first, then the gallery's order (newest first)."""
        return [*self.pending, *self.g.ids]

    def taken(self) -> set[str]:
        return {*self.g.ids, *self.pending, *(a['id'] for a in self.g.albums)}

    def holders(self, id_: str) -> list[str]:
        return [a['id'] for a in self.g.albums if id_ in a['items']]

    def known(self, sha: str) -> str | None:
        """The id of the image, saved or queued, that has this content."""
        return next((i['id'] for i in [*self.g.items, *self.pending.values()] if i.get('sha') == sha), None)

    def source_of(self, id_: str) -> Path | None:
        return self.sources.get(id_)

    @property
    def dirty(self) -> bool:
        return bool(self.pending or self.deleted or self.changes())

    # -- images --

    def queue(self, path: Path, sha: str | None = None) -> tuple[str, bool]:
        """The id `path` goes by: an image already holding its content, or a new pending one. True if it is new."""
        sha = sha or file_sha(path)
        if have := self.known(sha):
            return have, False
        stem = slug(path.stem)
        id_ = stem if stem not in self.taken() else f'{stem}-{sha[:6]}'
        self.pending[id_] = {'id': id_, 'sha': sha}
        self.sources[id_] = path
        return id_, True

    def place(self, album: dict, ids: list[str], before: str | None = None) -> None:
        """Put ids in an album before `before` (else at the end); ids already in it move there."""
        rest = [x for x in album['items'] if x not in ids]
        at = rest.index(before) if before in rest else len(rest)
        album['items'] = rest[:at] + list(dict.fromkeys(ids)) + rest[at:]

    def order_gallery(self, ids: list[str], before: str | None = None) -> None:
        """Move saved images within the gallery's own order (pending ones have no place in it yet)."""
        ids = [x for x in ids if x not in self.pending]
        order = [x for x in self.g.ids if x not in ids]
        at = order.index(before) if before in order else len(order)
        order = order[:at] + ids + order[at:]
        pos = {x: n for n, x in enumerate(order)}
        self.g.items.sort(key=lambda i: pos[i['id']])

    def take_out(self, album: dict, ids: list[str]) -> None:
        album['items'] = [x for x in album['items'] if x not in ids]
        self.g.forget(album, ids)
        for x in ids:
            if x in self.pending and not self.holders(x):
                self.discard(x)

    def discard(self, id_: str) -> None:
        self.pending.pop(id_, None)
        self.sources.pop(id_, None)

    def delete(self, ids: list[str]) -> None:
        """Off the site altogether: out of every album, and (at the next save) their web copies too."""
        for a in self.g.albums:
            a['items'] = [x for x in a['items'] if x not in ids]
            self.g.forget(a, ids)
        for x in ids:
            if x in self.pending:
                self.discard(x)
        self.deleted += [i for i in self.g.items if i['id'] in ids]
        self.g.items = [i for i in self.g.items if i['id'] not in ids]

    @staticmethod
    def fields(item: dict) -> list[tuple[str, object]]:
        """The editable fields of an image, in its order."""
        return [(k, v) for k, v in item.items() if k not in SYSTEM]

    @staticmethod
    def set_fields(item: dict, fields: list[tuple[str, object]]) -> None:
        """Replace an image's fields with these, in this order, after sitekit's own keys. Empty values are dropped;
        dates must be dates."""
        keep = {k: v for k, v in item.items() if k in SYSTEM}
        seen = set()
        for k, v in fields:
            k = k.strip()
            if not k or k in SYSTEM or k in seen:
                raise Problem(f'{k!r} can\'t be a field name' if not k or k in SYSTEM else f'{k!r} is there twice')
            seen.add(k)
            if k == 'date':
                check_date(v or None)
            if v not in (None, '', [], False):
                keep[k] = v
        item.clear()
        item.update(keep)

    # -- albums --

    def new_album(self, title: str, description: str = '', id_: str | None = None) -> dict:
        new = check_album_id(id_ or title, (a['id'] for a in self.g.albums), [*self.g.ids, *self.pending])
        album = {'id': new, 'title': title.strip() or new.replace('-', ' ').title(), 'items': [], 'created': now(), 'updated': now()}
        assign(album, {'description': description.strip()})
        self.g.albums.append(album)
        return album

    def rename_album(self, album: dict, new: str) -> None:
        if slug(new) == album['id']:
            return
        album['id'] = check_album_id(new, (a['id'] for a in self.g.albums if a is not album), [*self.g.ids, *self.pending])

    def move_album(self, id_: str, before: str | None) -> None:
        a = self.album(id_)
        rest = [x for x in self.g.albums if x is not a]
        at = next((n for n, x in enumerate(rest) if x['id'] == before), len(rest))
        self.g.albums[:] = rest[:at] + [a] + rest[at:]

    def delete_album(self, album: dict) -> None:
        self.g.albums.remove(album)
        for x in album['items']:
            if x in self.pending and not self.holders(x):
                self.discard(x)

    @staticmethod
    def set_album(album: dict, fields: dict) -> None:
        if fields.get('date') and not DATE.fullmatch(fields['date']):
            raise Problem(f'{fields["date"]!r} is not a date: use YYYY, YYYY-MM or YYYY-MM-DD')
        assign(album, fields)

    # -- what changed --

    def changes(self) -> list[str]:
        """What the next save would do, in words, for the commit message."""
        s, out = self.saved, []
        if made := [a['id'] for a in self.g.albums if a['id'] not in s['albums']]:
            out.append(f'new album{"s" * (len(made) > 1)} {", ".join(made)}')
        if gone := [x for x in s['albums'] if x not in {a['id'] for a in self.g.albums}]:
            out.append(f'remove album{"s" * (len(gone) > 1)} {", ".join(gone)}')
        edited = [a['id'] for a in self.g.albums if a['id'] in s['albums'] and json.dumps(a, sort_keys=True) != s['albums'][a['id']]]
        if edited:
            out.append(f'edit {", ".join(edited[:4])}{"…" if len(edited) > 4 else ""}')
        if [a['id'] for a in self.g.albums if a['id'] in s['albums']] != [x for x in s['order'] if x in {a['id'] for a in self.g.albums}]:
            out.append('reorder albums')
        if self.pending:
            out.append(f'add {len(self.pending)} image{"s" * (len(self.pending) != 1)}')
        if self.deleted:
            out.append(f'delete {len(self.deleted)} image{"s" * (len(self.deleted) != 1)}')
        if retouched := [i['id'] for i in self.g.items if i['id'] in s['items'] and json.dumps(i, sort_keys=True) != s['items'][i['id']]]:
            out.append(f'describe {", ".join(retouched[:4])}{"…" if len(retouched) > 4 else ""}')
        if [x for x in self.g.ids if x in s['items']] != [x for x in s['item_order'] if x in set(self.g.ids)]:
            out.append('reorder images')
        return out

    # -- saving --

    def check_disk(self) -> None:
        if (self.g.path.read_text() if self.g.path.exists() else '') != self.disk:
            raise Conflict('data/gallery.json changed on disk since the editor opened it')

    async def encode_pending(self, progress: Callable[[int, int, str], None] = lambda *_: None, jobs: int = 4) -> list[str]:
        """Encode every queued file. Those that work join the gallery (newest first, as `gallery add` puts them);
        those that fail stay queued. Returns the failures, one line each."""
        todo, done, failed, made = list(self.pending), 0, [], []
        gate = asyncio.Semaphore(jobs)

        async def one(id_: str) -> None:
            nonlocal done
            item = {**self.pending[id_], 'added': now()}
            try:
                async with gate:
                    await encode(self.site, self.sources[id_], item, self.g.masters)
            except Exception as e:  # noqa: BLE001  ffmpeg's errors, a vanished file: report it and keep the rest
                failed.append(f'{self.sources[id_].name}: {e}')
            else:
                fields = [(k, v) for k, v in self.pending[id_].items() if k not in SYSTEM]
                self.set_fields(item, fields + [(k, v) for k, v in item.items() if k not in SYSTEM and k not in dict(fields)])
                made.append(item)
                self.g.touched |= {item['src'], item['poster']}
                self.discard(id_)
            done += 1
            progress(done, len(todo), id_)

        progress(0, len(todo), '')
        await asyncio.gather(*map(one, todo))
        self.g.items[:0] = sorted(made, key=lambda i: natural(i['id']), reverse=True)
        return failed

    async def save(self, progress: Callable[[int, int, str], None] = lambda *_: None, commit: bool = True,
                   force: bool = False) -> list[str]:
        """Encode the queue, write data/gallery.json and commit what changed. Raises Conflict if the file changed on
        disk (unless `force`) and Problem if a file failed to encode, leaving the rest of the edits unsaved."""
        if not force:
            self.check_disk()
        for a in self.g.albums:
            if a.get('date'):
                check_date(a['date'])
        words = self.changes()
        if failed := await self.encode_pending(progress):
            raise Problem('not saved, these files did not encode (remove them or fix them, then save again):\n' + '\n'.join(failed))
        if not words:
            return ['nothing to save']
        for a in self.g.albums:
            if self.saved['albums'].get(a['id']) != json.dumps(a, sort_keys=True):
                self.g.touch(a)
        for item in self.deleted:
            self.g.drop_files(item)
        msg = 'gallery: ' + '; '.join(words)
        self.g.save(msg)
        out = [msg]
        if commit:
            try:
                if await gitremote.commit(self.site, self.g.touched, msg[:200]):
                    out.append('committed')
            except RuntimeError as e:
                out.append(f'saved but not committed: {e}')
        self.g.touched.clear()
        self.g.did.clear()
        self.deleted = []
        self.mark()
        return out

    async def publish(self, log: Callable[[str], None] = print) -> None:
        """Mirror full-size files to the bucket when one is set up, commit the gallery's new links, then push."""
        if self.dirty:
            raise Problem('save first')
        if self.media.get('remote') and self.media.get('masters'):
            if not shutil.which('rclone'):
                raise Problem('rclone is not installed; see https://rclone.org/install/')
            log('mirroring full-size files to the bucket…')
            try:
                await mirror.push(self.site, self.media)
            except SystemExit as e:
                raise Problem(str(e.code)) from None
            rel = self.g.path.relative_to(self.site).as_posix()
            if await gitremote.commit(self.site, [rel], 'gallery: point at the bucket'):
                log('committed the bucket links')
            self.load()
        log('pushing…')
        await gitremote.push(self.site, lambda text, kind=None: log(text))
        self.load()     # a push that had to rebase may have brought in someone else's gallery.json
        log('pushed')


def known_fields(item: dict) -> list[str]:
    """Fields the site knows that this image doesn't have yet, for the add menu."""
    return [k for k in IMAGE_FIELDS if k not in item]
