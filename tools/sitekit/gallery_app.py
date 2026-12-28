"""Gallery windows for the desktop, in GTK 4 and libadwaita.

    sitekit gallery send FILE…       a wizard: pick an album (the one used last comes first) or name a new one, and the
                                     files are encoded into it and committed
    sitekit gallery editor [FILE…]   albums on the left; the chosen album's details and images in the middle; the chosen
                                     image on the right, under a card of its fields you can move out of the way. The
                                     files given wait in a filmstrip along the top: drag them into an album to queue
                                     them. Save (Ctrl+S) encodes the queue, writes data/gallery.json and commits it;
                                     Publish mirrors full-size files to the bucket (when one is set up) and pushes.

Drags carry a kind and a list of values: files (from the filmstrip or the file manager), images (from the middle pane),
albums (from the left) and fields (within the fields card). Each place you can drop on takes the kinds that make sense.
Everything runs on GLib's main loop, which also runs asyncio, so encoding and git never block the window.
"""
from __future__ import annotations

import asyncio
import json
import sys
import traceback
import warnings
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from .common import load_toml, slug  # noqa: E402
from .gallery import DATE, IMAGE_NOTES, SHOWN, file_sha  # noqa: E402
from .gallery_session import (SYSTEM, Conflict, Session, SiteFiles, known_fields, last_album, media_files, pref,  # noqa: E402
                              remember, set_pref, thumbnail)
from .listing import Problem  # noqa: E402
from .pulse_ctl import ICONS  # noqa: E402

APP_ID = 'io.github.un1tz3r0.SitekitGallery'
VIDEO = {'.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi'}
MODES = {'cards': ('Cards', 'view-grid-symbolic'), 'icons': ('Icons', 'view-app-grid-symbolic'), 'rows': ('Rows', 'view-list-symbolic')}
LONG = ('caption', 'description')
CSS = '''
.tile { border-radius: 10px; padding: 6px; }
.poster { border-radius: 6px; background: alpha(currentColor, 0.06); }
.tile:drop(active), row:drop(active), .dropzone:drop(active) { box-shadow: inset 0 0 0 2px @accent_bg_color; border-radius: 10px; }
.badge { font-size: 0.72em; font-weight: 700; padding: 1px 7px; border-radius: 99px;
         background: alpha(@accent_bg_color, 0.9); color: @accent_fg_color; }
.badge.quiet { background: alpha(@window_bg_color, 0.8); color: @window_fg_color; }
.filmstrip { background: alpha(currentColor, 0.035); }
.state { font-size: 0.8em; }
.state.queued { color: @accent_color; font-weight: 600; }
.state.known { color: @success_color; }
.fields-panel { background: alpha(@window_bg_color, 0.93); border-radius: 12px; padding: 6px;
                box-shadow: 0 2px 10px alpha(black, 0.35), 0 0 0 1px alpha(currentColor, 0.08); }
.fields-panel .grip { opacity: 0.55; }
.fields-panel row { padding: 2px 0; }
.fields-panel .key { font-size: 0.85em; font-weight: 600; opacity: 0.75; }
.album-header { padding: 0; }
.pchip { border-radius: 99px; padding: 0 0 0 10px; background: alpha(currentColor, 0.08); }
.pchip button { min-height: 22px; min-width: 22px; padding: 0; }
.pchip.unknown { color: @warning_color; }
.pchips flowboxchild { padding: 0; }
.dim { opacity: 0.6; }
'''

TASKS: set[asyncio.Task] = set()


def spawn(coro, on_error: Callable[[BaseException], None] | None = None) -> asyncio.Task:
    """Run a coroutine on the main loop; failures go to on_error, else to stderr."""
    task = asyncio.get_running_loop().create_task(coro)
    TASKS.add(task)

    def done(t: asyncio.Task) -> None:
        TASKS.discard(t)
        if not t.cancelled() and (e := t.exception()):
            if on_error:
                on_error(e)
            else:
                traceback.print_exception(e)
    task.add_done_callback(done)
    return task


# ---- pictures ----

class Images:
    """Textures for tiles, made off the main thread: site posters as they are (from git when the checkout lacks them),
    local files from a cached thumbnail."""

    def __init__(self, files: SiteFiles | None = None):
        self.files = files
        self.cache: dict[str, Gdk.Texture | None] = {}
        self.gate: asyncio.Semaphore | None = None

    async def texture(self, path: Path, local: bool) -> Gdk.Texture | None:
        key = f'{local}:{path}'
        if key not in self.cache:
            self.gate = self.gate or asyncio.Semaphore(6)
            async with self.gate:
                if key not in self.cache:
                    if local:
                        path = await thumbnail(path)
                    elif self.files:
                        path = await self.files.get(path)
                    self.cache[key] = await load_texture(path)
        return self.cache[key]

    def show(self, picture: Poster, path: Path | None, local: bool) -> None:
        key = f'{local}:{path}'
        picture.want = key
        if path is None:
            return picture.set_paintable(None)
        if key in self.cache:
            return picture.set_paintable(self.cache[key])
        picture.set_paintable(None)

        async def load():
            tex = await self.texture(path, local)
            if getattr(picture, 'want', None) == key:
                picture.set_paintable(tex)
        spawn(load())


async def load_texture(path: Path | None) -> Gdk.Texture | None:
    if not path or not path.exists():
        return None
    try:
        return await asyncio.to_thread(Gdk.Texture.new_from_filename, str(path))
    except GLib.Error:
        return None


class Fixed(Gtk.LayoutManager):
    """Asks for exactly w×h and gives every child all of it, whatever the child's natural size."""

    def __init__(self, w: int, h: int):
        super().__init__()
        self.w, self.h = w, h

    def do_measure(self, _widget, orientation, _for_size):
        n = self.w if orientation == Gtk.Orientation.HORIZONTAL else self.h
        return n, n, -1, -1

    def do_allocate(self, widget, width, height, baseline):
        child = widget.get_first_child()
        while child:
            child.allocate(width, height, baseline, None)
            child = child.get_next_sibling()


class Poster(Gtk.Box):
    """A picture cropped to fill a fixed box, so big images don't make their tile big."""

    def __init__(self, w: int, h: int | None = None):
        super().__init__()
        self.set_layout_manager(Fixed(w, h or w))
        self.pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        self.append(self.pic)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.add_css_class('poster')

    def set_paintable(self, paintable) -> None:
        self.pic.set_paintable(paintable)


def poster(w: int, h: int | None = None) -> Poster:
    return Poster(w, h)


def label(text: str = '', *classes: str, **kw) -> Gtk.Label:
    lab = Gtk.Label(label=text, xalign=kw.pop('xalign', 0), ellipsize=kw.pop('ellipsize', Pango.EllipsizeMode.END), **kw)
    for c in classes:
        lab.add_css_class(c)
    return lab


def badge(text: str, quiet: bool = False) -> Gtk.Label:
    b = Gtk.Label(label=text, halign=Gtk.Align.START, valign=Gtk.Align.START, margin_start=6, margin_top=6)
    b.add_css_class('badge')
    if quiet:
        b.add_css_class('quiet')
    return b


def text_view(text: str, on_change: Callable[[str], None], lines: int = 4) -> Gtk.ScrolledWindow:
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=6, bottom_margin=6, left_margin=8, right_margin=8)
    view.get_buffer().set_text(text)
    view.get_buffer().connect('changed', lambda b: on_change(b.get_text(b.get_start_iter(), b.get_end_iter(), False)))
    scroll = Gtk.ScrolledWindow(child=view, min_content_height=lines * 20, max_content_height=lines * 40, propagate_natural_height=True,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
    scroll.add_css_class('card')
    scroll.view = view
    return scroll


class ProjectChips(Gtk.Box):
    """The projects an image or album shows: a chip for each, × to unlink it, and + to link one from the site's list,
    found by typing. Calls on_change with the new list of ids."""

    def __init__(self, catalog: list[dict], on_change: Callable[[list[str]], None]):
        super().__init__(spacing=4)
        self.catalog, self.on_change, self.ids = {p['id']: p for p in catalog}, on_change, []
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, hexpand=True, row_spacing=4, column_spacing=4,
                                max_children_per_line=12, valign=Gtk.Align.CENTER)
        self.flow.add_css_class('pchips')
        self.none = label('No projects', 'dim', 'caption', hexpand=True)
        self.search = Gtk.SearchEntry(placeholder_text='Find a project')
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, activate_on_single_click=True)
        self.list.add_css_class('navigation-sidebar')
        for p in catalog:
            row = Gtk.ListBoxRow()
            row.id, row.text = p['id'], f"{p['title']} {p['id']}".lower()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=4, margin_end=4)
            box.append(label(p['title']))
            box.append(label(p['id'], 'caption', 'dim'))
            row.set_child(box)
            self.list.append(row)
        self.list.set_filter_func(lambda r: r.id not in self.ids and all(w in r.text for w in self.search.get_text().lower().split()))
        self.list.connect('row-activated', lambda _l, r: self.add(r.id))
        self.search.connect('search-changed', lambda *_: self.list.invalidate_filter())
        self.search.connect('activate', lambda *_: (r := self.first()) and self.add(r.id))
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=280)
        pane.append(self.search)
        pane.append(Gtk.ScrolledWindow(child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                       max_content_height=320))
        self.popover = Gtk.Popover(child=pane)
        self.popover.connect('show', lambda *_: (self.search.set_text(''), self.list.invalidate_filter(), self.search.grab_focus()))
        self.button = Gtk.MenuButton(icon_name='list-add-symbolic', tooltip_text='Link a project', popover=self.popover, valign=Gtk.Align.CENTER)
        self.button.add_css_class('flat')
        for w in (self.flow, self.none, self.button):
            self.append(w)

    def first(self) -> Gtk.ListBoxRow | None:
        n = 0
        while (r := self.list.get_row_at_index(n)) and not r.get_child_visible():
            n += 1
        return r

    def set(self, ids: list[str]) -> None:
        self.ids = list(ids or [])
        self.flow.remove_all()
        for id_ in self.ids:
            p = self.catalog.get(id_)
            chip = Gtk.Box(spacing=2, tooltip_text=id_ if p else f'{id_}: the site lists no such project, so it shows no link')
            chip.add_css_class('pchip')
            if not p:
                chip.add_css_class('unknown')
            chip.append(label(p['title'] if p else id_, valign=Gtk.Align.CENTER))
            rm = Gtk.Button(icon_name='window-close-symbolic', tooltip_text='Unlink this project')
            rm.add_css_class('flat')
            rm.add_css_class('circular')
            rm.connect('clicked', lambda _b, x=id_: self.change([i for i in self.ids if i != x]))
            chip.append(rm)
            self.flow.append(chip)
        self.flow.set_visible(bool(self.ids))
        self.none.set_visible(not self.ids)

    def add(self, id_: str) -> None:
        self.popover.popdown()
        if id_ not in self.ids:
            self.change([*self.ids, id_])

    def change(self, ids: list[str]) -> None:
        self.set(ids)
        self.on_change(list(ids))


# ---- drag and drop ----

def payload(kind: str, values: list[str]) -> GObject.Value:
    return GObject.Value(GObject.TYPE_STRING, '\n'.join([kind, *values]))


def unpack(value) -> tuple[str, list[str]]:
    if isinstance(value, Gdk.FileList):
        return 'file', [f.get_path() for f in value.get_files() if f.get_path()]
    if isinstance(value, str) and value:
        kind, *rest = value.split('\n')
        return kind, rest
    return '', []


def drag_source(widget: Gtk.Widget, make: Callable[[], tuple[str, list[str]] | None], handle: Gtk.Widget | None = None) -> None:
    """Make `handle` (default: the widget) start a drag of what make() returns, showing `widget` under the pointer."""
    src = Gtk.DragSource(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)

    def prepare(_s, _x, _y):
        got = make()
        return Gdk.ContentProvider.new_for_value(payload(*got)) if got and got[1] else None
    src.connect('prepare', prepare)
    src.connect('drag-begin', lambda s, _d: s.set_icon(Gtk.WidgetPaintable.new(widget), 16, 16))
    (handle or widget).add_controller(src)


def drop_target(widget: Gtk.Widget, on_drop: Callable[[str, list[str], float, float], bool]) -> None:
    t = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
    t.set_gtypes([Gdk.FileList.__gtype__, GObject.TYPE_STRING])
    t.connect('drop', lambda _t, value, x, y: bool(on_drop(*unpack(value), x, y)))
    widget.add_controller(t)


def confirm(parent: Gtk.Widget, heading: str, body: str, responses: list[tuple[str, str, str | None]], then: Callable[[str], None]) -> None:
    """An alert with (id, label, appearance) responses; the first is the cancel response."""
    d = Adw.AlertDialog(heading=heading, body=body)
    for rid, text, look in responses:
        d.add_response(rid, text)
        if look:
            d.set_response_appearance(rid, {'suggested': Adw.ResponseAppearance.SUGGESTED,
                                            'destructive': Adw.ResponseAppearance.DESTRUCTIVE}[look])
    d.set_close_response(responses[0][0])
    d.set_default_response(responses[-1][0])
    d.connect('response', lambda _d, rid: then(rid))
    d.present(parent)


# ---- the filmstrip ----

class Filmstrip(Gtk.Box):
    """The files from the command line (and any added later), as tiles you drag into albums. Each says whether it is
    already in the gallery or queued to go in."""

    def __init__(self, win: EditorWindow):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win, self.paths, self.shas = win, [], {}
        self.add_css_class('filmstrip')
        bar = Gtk.Box(spacing=6, margin_start=12, margin_end=8, margin_top=4)
        self.title = label('', 'heading', hexpand=True)
        add = Gtk.Button(icon_name='list-add-symbolic', tooltip_text='Add files… (Ctrl+O)', action_name='win.open')
        clear = Gtk.Button(icon_name='edit-clear-all-symbolic', tooltip_text='Take the chosen files off the strip')
        clear.connect('clicked', lambda *_: self.drop_selected())
        for b in (add, clear):
            b.add_css_class('flat')
        bar.append(self.title)
        bar.append(add)
        bar.append(clear)
        self.flow = Gtk.FlowBox(orientation=Gtk.Orientation.VERTICAL, min_children_per_line=1, max_children_per_line=1,
                                selection_mode=Gtk.SelectionMode.MULTIPLE, activate_on_single_click=True,
                                column_spacing=4, margin_start=8, margin_end=8, margin_bottom=4, halign=Gtk.Align.START)
        self.flow.connect('child-activated', lambda _f, child: self.win.preview_file(child.path))
        self.empty = label('Drop image and video files here, or name them on the command line', 'dim',
                           xalign=0.5, hexpand=True, height_request=120)
        self.stack = Gtk.Stack(vhomogeneous=False)
        self.scroll = Gtk.ScrolledWindow(child=self.flow, vscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=150)
        self.stack.add_named(self.empty, 'empty')
        self.stack.add_named(self.scroll, 'strip')
        self.stack.add_css_class('dropzone')
        drop_target(self.stack, lambda kind, vals, *_: kind == 'file' and self.add(map(Path, vals)) is None)
        self.append(bar)
        self.append(self.stack)
        self.tiles: dict[Path, Gtk.FlowBoxChild] = {}
        self.render()

    def add(self, paths) -> None:
        new = [p for p in media_files(paths) if p not in self.paths]
        self.paths += new
        for p in new:
            self.flow.append(self.tile(p))
        self.render()
        spawn(self.hash(new))

    async def hash(self, paths: list[Path]) -> None:
        for p in paths:
            try:
                self.shas[p] = await asyncio.to_thread(file_sha, p)
            except OSError:
                continue
            self.update(p)

    def tile(self, path: Path) -> Gtk.FlowBoxChild:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        pic = poster(140, 104)
        self.win.images.show(pic, path, True)
        over = Gtk.Overlay(child=pic)
        if path.suffix.lower() in VIDEO:
            over.add_overlay(badge('video', quiet=True))
        box.append(over)
        box.append(label(path.name, max_width_chars=16, width_chars=16, ellipsize=Pango.EllipsizeMode.MIDDLE, tooltip_text=str(path)))
        state = label('', 'state', max_width_chars=16, width_chars=16)
        box.append(state)
        child = Gtk.FlowBoxChild(child=box)
        child.add_css_class('tile')
        child.path, child.state = path, state
        drag_source(child, lambda: ('file', [str(c.path) for c in self.chosen(child)]))
        self.tiles[path] = child
        return child

    def chosen(self, child: Gtk.FlowBoxChild) -> list[Gtk.FlowBoxChild]:
        sel = self.flow.get_selected_children()
        return sel if child in sel else [child]

    def drop_selected(self) -> None:
        for c in self.flow.get_selected_children():
            self.paths.remove(c.path)
            self.tiles.pop(c.path, None)
            self.flow.remove(c)
        self.render()

    def render(self) -> None:
        n = len(self.paths)
        self.title.set_label(f'{n} file{"s" * (n != 1)} to add' if n else 'Files to add')
        self.stack.set_visible_child_name('strip' if n else 'empty')
        for p in self.paths:
            self.update(p)

    def update(self, path: Path) -> None:
        child = self.tiles.get(path)
        if not child:
            return
        s = self.win.session
        queued = next((i for i, src in s.sources.items() if src == path), None)
        have = s.known(self.shas[path]) if path in self.shas else None
        for c in ('queued', 'known'):
            child.state.remove_css_class(c)
        if queued:
            where = s.holders(queued)
            child.state.set_label('queued' + (f' → {", ".join(where)}' if where else ''))
            child.state.add_css_class('queued')
        elif have:
            where = s.holders(have)
            child.state.set_label(f'in {", ".join(where)}' if where else f'in the gallery: {have}')
            child.state.add_css_class('known')
        else:
            child.state.set_label('not in the gallery' if path in self.shas else '…')
        child.set_tooltip_text(f'{path}\n{child.state.get_label()}')


# ---- the left pane: albums ----

class AlbumList(Gtk.ScrolledWindow):
    def __init__(self, win: EditorWindow):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.win, self.quiet = win, False
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.list.add_css_class('navigation-sidebar')
        self.list.connect('row-selected', lambda _l, row: self.quiet or (row and self.win.select_album(row.album)))
        self.set_child(self.list)
        self.rows: dict[str | None, Gtk.ListBoxRow] = {}

    def render(self) -> None:
        self.quiet = True
        self.list.remove_all()
        self.rows = {}
        s = self.win.session
        self.list.append(self.row(None, 'All images', f'{len(s.all_ids())} images', s.all_ids()[:1]))
        for a in s.albums:
            n = len(a['items'])
            queued = sum(1 for x in a['items'] if s.is_pending(x))
            sub = ' · '.join(filter(None, [f'{n} image{"s" * (n != 1)}', a.get('date'), f'{queued} queued' if queued else '']))
            self.list.append(self.row(a, a.get('title') or a['id'], sub, self.cover_ids(a)))
        current = self.win.album
        if (row := self.rows.get(current['id'] if current else None)):
            self.list.select_row(row)
        self.quiet = False

    def cover_ids(self, a: dict) -> list[str]:
        if isinstance(a.get('thumb'), str) and a['thumb'] != 'random':
            return [a['thumb']]
        if isinstance(a.get('cover'), list) and a['cover']:
            return a['cover'][:1]
        return a['items'][:1]

    def row(self, album: dict | None, title: str, sub: str, cover: list[str]) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=10, margin_top=4, margin_bottom=4)
        pic = poster(52)
        if cover:
            self.win.show_poster(pic, cover[0])
        else:
            pic.set_paintable(None)
        box.append(pic)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        text.append(label(title, 'heading'))
        text.append(label(sub, 'caption', 'dim'))
        box.append(text)
        if album:
            for flag, icon, tip in (('featured', 'starred-symbolic', 'Featured'), ('hidden', 'view-conceal-symbolic', 'Hidden')):
                if album.get(flag):
                    box.append(Gtk.Image(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER))
        row = Gtk.ListBoxRow(child=box)
        row.album = album
        self.rows[album['id'] if album else None] = row
        if album:
            drag_source(row, lambda: ('album', [album['id']]))
        drop_target(row, lambda kind, vals, x, y: self.win.drop(kind, vals, album, None, onto_album=True))
        click = Gtk.GestureClick(button=3)
        click.connect('pressed', lambda _g, _n, x, y: album and self.menu(row, album, x, y))
        row.add_controller(click)
        return row

    def menu(self, row: Gtk.ListBoxRow, album: dict, x: float, y: float) -> None:
        self.list.select_row(row)
        m = Gio.Menu()
        m.append('Move Up', 'win.album-up')
        m.append('Move Down', 'win.album-down')
        m.append('Delete Album…', 'win.album-delete')
        pop = Gtk.PopoverMenu.new_from_model(m)
        pop.set_parent(row)
        pop.set_pointing_to(Gdk.Rectangle(int(x), int(y), 1, 1))
        pop.connect('closed', lambda p: GLib.idle_add(p.unparent))
        pop.popup()


# ---- the middle pane: one album ----

class AlbumHeader(Gtk.Box):
    """The album's words and flags, and under them the switch between cards, icons and rows."""

    def __init__(self, win: EditorWindow):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=12, margin_end=12, margin_top=12)
        self.win, self.quiet, self.album = win, False, None
        self.card = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.card.add_css_class('boxed-list')
        self.append(self.card)
        bar = Gtk.Box(spacing=8)
        self.count = label('', 'dim', hexpand=True)
        self.modes = Adw.ToggleGroup()
        for name, (title, icon) in MODES.items():
            self.modes.add(Adw.Toggle(name=name, icon_name=icon, tooltip=title))
        self.modes.set_active_name(pref('view', 'cards') if pref('view', 'cards') in MODES else 'cards')
        self.modes.connect('notify::active-name', lambda *_: (set_pref('view', self.mode), self.win.items.render()))
        bar.append(self.count)
        bar.append(self.modes)
        self.append(bar)

    @property
    def mode(self) -> str:
        return self.modes.get_active_name() or 'cards'

    def render(self, album: dict | None) -> None:
        self.quiet, self.album = True, album
        self.card.remove_all()
        s = self.win.session
        if album is None:
            orphans = sum(1 for x in s.all_ids() if not s.holders(x))
            r = Adw.ActionRow(title='All images', subtitle=f'Newest first, the order of #gallery/all · {orphans} in no album')
            r.add_prefix(Gtk.Image(icon_name='image-x-generic-symbolic'))
            self.card.append(r)
        else:
            self.entries = {}
            for key, title in (('title', 'Title'), ('subtitle', 'Subtitle')):
                self.card.append(self.entry(key, title))
            row = Adw.PreferencesRow(activatable=False)
            box = Gtk.Box(spacing=12, margin_start=12, margin_end=6, margin_top=6, margin_bottom=6)
            box.append(label('Projects', 'dim'))
            chips = ProjectChips(s.projects, lambda ids: self.set('projects', ids))
            chips.set(album.get('projects', []))
            box.append(chips)
            row.set_child(box)
            self.card.append(row)
            more = Adw.ExpanderRow(title='Details', subtitle=self.summary(album))
            for key, title in (('date', 'Date (YYYY, YYYY-MM or YYYY-MM-DD)'), ('location', 'Location')):
                more.add_row(self.entry(key, title))
            addr = Adw.EntryRow(title='Address (#gallery/…)', text=album['id'], show_apply_button=True)
            addr.connect('apply', lambda r: self.rename(r))
            more.add_row(addr)
            desc = Adw.PreferencesRow(activatable=False)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_start=12, margin_end=12, margin_top=8, margin_bottom=10)
            box.append(label('Description (markdown)', 'caption', 'dim'))
            box.append(text_view(album.get('description', ''), lambda t: self.set('description', t), lines=4))
            desc.set_child(box)
            more.add_row(desc)
            for key, title, sub in (('featured', 'Featured', "In the gallery's and the home page's carousels"),
                                    ('hidden', 'Hidden', 'Kept, but left off the site')):
                sw = Adw.SwitchRow(title=title, subtitle=sub, active=bool(album.get(key)))
                sw.connect('notify::active', lambda r, _p, k=key: self.set(k, r.get_active()))
                more.add_row(sw)
            cover = Adw.ActionRow(title='Cover and thumbnail', subtitle=self.covers(album))
            reset = Gtk.Button(label='Use a Collage', valign=Gtk.Align.CENTER, tooltip_text='Right-click images to choose them instead')
            reset.connect('clicked', lambda *_: self.reset_cover(cover))
            cover.add_suffix(reset)
            more.add_row(cover)
            self.more = more
            self.card.append(more)
        self.recount()
        self.quiet = False

    def entry(self, key: str, title: str) -> Adw.EntryRow:
        r = Adw.EntryRow(title=title, text=self.album.get(key, ''))
        r.connect('changed', lambda e: self.set(key, e.get_text().strip()))
        self.entries[key] = r
        return r

    def summary(self, a: dict) -> str:
        return ' · '.join(filter(None, [a.get('date'), a.get('location'), 'featured' if a.get('featured') else '',
                                        'hidden' if a.get('hidden') else ''])) or 'date, place, address, story, flags, cover'

    def covers(self, a: dict) -> str:
        cover = a.get('cover')
        c = 'a collage' if not cover else 'random' if cover == 'random' else ', '.join(cover)
        return f'Cover: {c} · thumbnail: {a.get("thumb") or "a collage"}'

    def set(self, key: str, value) -> None:
        if self.quiet or not self.album:
            return
        try:
            Session.set_album(self.album, {key: value})
            if key in self.entries:
                self.entries[key].remove_css_class('error')
        except Problem:
            self.entries[key].add_css_class('error')
            return
        self.more.set_subtitle(self.summary(self.album))
        self.win.album_changed()

    def rename(self, row: Adw.EntryRow) -> None:
        try:
            self.win.session.rename_album(self.album, row.get_text())
        except Problem as e:
            row.set_text(self.album['id'])
            return self.win.toast(str(e))
        row.set_text(self.album['id'])
        self.win.album_changed()

    def reset_cover(self, row: Adw.ActionRow) -> None:
        for k in ('cover', 'thumb'):
            self.album.pop(k, None)
        row.set_subtitle(self.covers(self.album))
        self.win.album_changed()

    def recount(self) -> None:
        ids = self.win.current_ids()
        queued = sum(1 for x in ids if self.win.session.is_pending(x))
        self.count.set_label(f'{len(ids)} image{"s" * (len(ids) != 1)}' + (f', {queued} queued' if queued else ''))


class ItemsView(Gtk.Box):
    """The album's images as cards, icons or rows. Drag to reorder or into another album; drop files to queue them.
    It scrolls with the album header above it, so opening the header's details never squeezes it out."""

    def __init__(self, win: EditorWindow):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        self.win = win
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.MULTIPLE, activate_on_single_click=False, valign=Gtk.Align.START,
                                homogeneous=True, row_spacing=4, column_spacing=4, margin_start=10, margin_end=10,
                                margin_top=6, margin_bottom=12, vexpand=True)
        self.flow.connect('selected-children-changed', lambda f: self.win.item_selected(self.selected()[-1:] or [None]))
        self.append(self.flow)
        self.add_css_class('dropzone')
        drop_target(self, lambda kind, vals, *_: self.win.drop(kind, vals, self.win.album, None))
        click = Gtk.GestureClick(button=3)
        click.connect('pressed', self.menu)
        self.flow.add_controller(click)
        keys = Gtk.ShortcutController()
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string('Delete'), Gtk.NamedAction.new('win.remove')))
        self.flow.add_controller(keys)
        self.tiles: dict[str, Gtk.FlowBoxChild] = {}

    def selected(self) -> list[str]:
        return [c.id for c in sorted(self.flow.get_selected_children(), key=lambda c: c.get_index())]

    def render(self, keep: list[str] | None = None) -> None:
        keep = self.selected() if keep is None else keep
        mode = self.win.header.mode
        self.flow.remove_all()
        self.tiles = {}
        self.flow.set_max_children_per_line(1 if mode == 'rows' else 30)
        self.flow.set_homogeneous(mode != 'rows')
        for id_ in self.win.current_ids():
            child = self.tile(id_, mode)
            self.flow.append(child)
            self.tiles[id_] = child
        for id_ in keep:
            if id_ in self.tiles:
                self.flow.select_child(self.tiles[id_])
        self.win.header.recount()

    def tile(self, id_: str, mode: str) -> Gtk.FlowBoxChild:
        s, item = self.win.session, self.win.session.item(id_) or {'id': id_}
        size = {'cards': 180, 'icons': 92, 'rows': 52}[mode]
        pic = poster(size)
        self.win.show_poster(pic, id_)
        over = Gtk.Overlay(child=pic)
        flags = [b for b in (badge('queued') if s.is_pending(id_) else None,
                             badge('hidden', quiet=True) if item.get('hidden') else None) if b]
        if flags and mode != 'rows':
            stack = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=Gtk.Align.START, valign=Gtk.Align.START)
            for b in flags:
                stack.append(b)
            over.add_overlay(stack)
        if mode == 'icons':
            body = over
        elif mode == 'cards':
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            body.append(over)
            body.title = label('', 'heading', max_width_chars=18, width_chars=18)
            body.sub = label('', 'caption', 'dim', max_width_chars=18, width_chars=18)
            body.append(body.title)
            body.append(body.sub)
        else:
            body = Gtk.Box(spacing=12)
            body.append(over)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
            body.title = label('', 'heading')
            body.sub = label('', 'caption', 'dim')
            words.append(body.title)
            words.append(body.sub)
            body.append(words)
            for b in flags:
                b.set_valign(Gtk.Align.CENTER)
                body.append(b)
        child = Gtk.FlowBoxChild(child=body)
        child.add_css_class('tile')
        child.id, child.body = id_, body
        self.describe(child)
        drag_source(child, lambda: ('item', self.selected() if child.is_selected() else [id_]))
        drop_target(child, lambda kind, vals, x, y: self.win.drop(kind, vals, self.win.album, self.before(child, x, y)))
        return child

    def describe(self, child: Gtk.FlowBoxChild) -> None:
        s = self.win.session
        item = s.item(child.id) or {}
        title = item.get('title') or child.id
        bits = [SHOWN.get(item.get('kind'), item.get('kind')) or 'queued', item.get('date')]
        if item.get('w'):
            bits.insert(1, f'{item["w"]}×{item["h"]}')
        if self.win.album is None and (where := s.holders(child.id)):
            bits.append('in ' + ', '.join(where))
        child.set_tooltip_text(f'{child.id}\n' + ' · '.join(filter(None, bits)))
        if hasattr(child.body, 'title'):
            child.body.title.set_label(title)
            child.body.sub.set_label(' · '.join(filter(None, bits)))

    def before(self, child: Gtk.FlowBoxChild, x: float, y: float) -> str | None:
        """The id a drop on `child` goes in front of: the child itself, or the next one when dropped on its far half."""
        ids = list(self.tiles)
        far = y > child.get_height() / 2 if self.win.header.mode == 'rows' else x > child.get_width() / 2
        n = ids.index(child.id) + far
        return ids[n] if n < len(ids) else None

    def menu(self, _g, _n, x, y) -> None:
        child = self.flow.get_child_at_pos(x, y)
        if not child:
            return
        if not child.is_selected():
            self.flow.unselect_all()
            self.flow.select_child(child)
        m = Gio.Menu()
        if self.win.album:
            m.append('Use as Thumbnail', 'win.thumb')
            m.append('Add to Cover', 'win.cover')
            m.append('Move to Start', 'win.first')
            m.append('Move to End', 'win.last')
            m.append('Take Out of Album', 'win.remove')
        m.append('Delete from Gallery…', 'win.delete')
        pop = Gtk.PopoverMenu.new_from_model(m)
        pop.set_parent(self.flow)
        pop.set_pointing_to(Gdk.Rectangle(int(x), int(y), 1, 1))
        pop.connect('closed', lambda p: GLib.idle_add(p.unparent))
        pop.popup()


# ---- the right pane: one image and its fields ----

class FieldRow(Gtk.ListBoxRow):
    def __init__(self, panel: FieldsPanel, key: str, value):
        super().__init__(activatable=False, selectable=False)
        self.panel, self.key = panel, key
        self.kind = 'bool' if key == 'hidden' or isinstance(value, bool) else 'long' if key in LONG else \
            'text' if isinstance(value, str) or value is None else 'json'
        box = Gtk.Box(spacing=6, margin_top=2, margin_bottom=2)
        grip = Gtk.Image(icon_name='list-drag-handle-symbolic', valign=Gtk.Align.START, margin_top=8, tooltip_text='Drag to reorder')
        grip.add_css_class('grip')
        grip.set_cursor_from_name('grab')
        box.append(grip)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        col.append(label(key, 'key', tooltip_text=IMAGE_NOTES.get(key)))
        if self.kind == 'bool':
            self.input = Gtk.Switch(active=bool(value), halign=Gtk.Align.START)
            self.input.connect('notify::active', lambda *_: panel.apply())
        elif self.kind == 'long':
            self.input = text_view(value or '', lambda _t: panel.apply(), lines=3)
        else:
            self.input = Gtk.Entry(text=(value or '') if self.kind == 'text' else json.dumps(value, ensure_ascii=False),
                                   placeholder_text=IMAGE_NOTES.get(key, ''), hexpand=True)
            self.input.connect('changed', lambda *_: panel.apply())
        col.append(self.input)
        box.append(col)
        rm = Gtk.Button(icon_name='window-close-symbolic', valign=Gtk.Align.START, tooltip_text=f'Remove {key}')
        rm.add_css_class('flat')
        rm.add_css_class('circular')
        rm.connect('clicked', lambda *_: panel.remove(self))
        box.append(rm)
        self.set_child(box)
        drag_source(self, lambda: ('field', [str(self.get_index())]), handle=grip)
        drop_target(self, lambda kind, vals, x, y: kind == 'field' and panel.move(int(vals[0]), self, y > self.get_height() / 2))

    def focus(self) -> None:
        (self.input.view if self.kind == 'long' else self.input).grab_focus()

    def value(self):
        if self.kind == 'bool':
            return self.input.get_active()
        if self.kind == 'long':
            b = self.input.view.get_buffer()
            return b.get_text(b.get_start_iter(), b.get_end_iter(), False).strip()
        text = self.input.get_text().strip()
        if self.kind == 'json':
            try:
                return json.loads(text)
            except ValueError:
                return text
        return text

    def mark(self, bad: bool) -> None:
        if isinstance(self.input, Gtk.Entry):
            (self.input.add_css_class if bad else self.input.remove_css_class)('error')


class FieldsPanel(Gtk.Box):
    """A card over the picture with the image's fields: drag it by its top bar, fold it up, drag fields by their
    handles to reorder them, × to remove one and + to add one."""

    def __init__(self, win: EditorWindow):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4, halign=Gtk.Align.START, valign=Gtk.Align.START,
                         margin_start=16, margin_top=16, width_request=320)
        self.win, self.item, self.loading = win, None, False
        self.add_css_class('fields-panel')
        top = Gtk.Box(spacing=6, margin_start=4)
        grip = Gtk.Image(icon_name='list-drag-handle-symbolic', tooltip_text='Drag to move this card')
        grip.add_css_class('grip')
        self.title = label('', 'heading', hexpand=True, max_width_chars=30)
        self.fold = Gtk.ToggleButton(icon_name='pan-up-symbolic', tooltip_text='Fold')
        self.fold.add_css_class('flat')
        self.fold.connect('toggled', lambda b: (self.body.set_reveal_child(not b.get_active()),
                                                b.set_icon_name('pan-down-symbolic' if b.get_active() else 'pan-up-symbolic')))
        for w in (grip, self.title, self.fold):
            top.append(w)
        top.set_cursor_from_name('move')
        drag = Gtk.GestureDrag()
        drag.connect('drag-begin', lambda *_: setattr(self, 'origin', (self.get_margin_start(), self.get_margin_top())))
        drag.connect('drag-update', self.dragged)
        top.add_controller(drag)
        self.append(top)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.info = label('', 'caption', 'dim', wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, ellipsize=Pango.EllipsizeMode.NONE,
                          max_width_chars=38, margin_start=4, selectable=True)
        inner.append(self.info)
        self.chips_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_start=4)
        self.chips_box.append(label('projects', 'key', tooltip_text=IMAGE_NOTES['projects']))
        self.chips = ProjectChips(win.session.projects, lambda _ids: self.apply())
        self.chips_box.append(self.chips)
        inner.append(self.chips_box)
        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.rows.add_css_class('boxed-list')
        scroll = Gtk.ScrolledWindow(child=self.rows, hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                    max_content_height=460)
        inner.append(scroll)
        self.empty = label('No fields yet: + adds one', 'caption', 'dim', margin_start=4)
        inner.append(self.empty)
        self.scroll = scroll
        self.add_menu = Gtk.MenuButton(icon_name='list-add-symbolic', tooltip_text='Add a field', halign=Gtk.Align.START)
        self.add_menu.add_css_class('flat')
        self.popover = Gtk.Popover()
        self.popover.connect('show', lambda *_: self.fill_menu())
        self.add_menu.set_popover(self.popover)
        inner.append(self.add_menu)
        self.body = Gtk.Revealer(child=inner, reveal_child=True)
        self.append(self.body)

    def dragged(self, _g, dx: float, dy: float) -> None:
        parent = self.get_parent()
        x0, y0 = self.origin
        maxx = max(0, parent.get_width() - self.get_width()) if parent else 10_000
        maxy = max(0, parent.get_height() - 48) if parent else 10_000
        self.set_margin_start(int(min(max(0, x0 + dx), maxx)))
        self.set_margin_top(int(min(max(0, y0 + dy), maxy)))

    def load(self, item: dict | None, info: str) -> None:
        self.loading, self.item = True, item
        self.rows.remove_all()
        self.set_visible(item is not None)
        if item:
            self.title.set_label(item['id'])
            self.info.set_label(info)
            self.chips.set(item.get('projects', []))
            for k, v in Session.fields(item):
                if k != 'projects':
                    self.rows.append(FieldRow(self, k, v))
        self.loading = False
        self.sync()

    def sync(self) -> None:
        have = self.rows.get_row_at_index(0) is not None
        self.scroll.set_visible(have)
        self.empty.set_visible(not have)

    def all_rows(self) -> list[FieldRow]:
        out, n = [], 0
        while (r := self.rows.get_row_at_index(n)):
            out.append(r)
            n += 1
        return out

    def fill_menu(self) -> None:
        have = {r.key for r in self.all_rows()}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_start=4, margin_end=4, margin_top=4, margin_bottom=4)
        for k in known_fields({k: 1 for k in have | {'projects'}}):
            b = Gtk.Button(label=k, tooltip_text=IMAGE_NOTES.get(k))
            b.add_css_class('flat')
            b.get_child().set_xalign(0)
            b.connect('clicked', lambda _b, k=k: self.add_field(k))
            box.append(b)
        if box.get_first_child():
            box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        custom = Gtk.Box(spacing=4)
        name = Gtk.Entry(placeholder_text='custom field name', hexpand=True)
        go = Gtk.Button(icon_name='list-add-symbolic', tooltip_text='Add this field')
        add = lambda *_: name.get_text().strip() and self.add_field(name.get_text().strip())
        name.connect('activate', add)
        go.connect('clicked', add)
        custom.append(name)
        custom.append(go)
        box.append(custom)
        self.popover.set_child(box)

    def add_field(self, key: str) -> None:
        self.popover.popdown()
        if key in {r.key for r in self.all_rows()}:
            return self.win.toast(f'{key} is there already')
        if key in SYSTEM:
            return self.win.toast(f'{key} is kept by sitekit itself')
        row = FieldRow(self, key, True if key == 'hidden' else None)
        self.rows.append(row)
        self.sync()
        row.focus()
        self.apply()

    def remove(self, row: FieldRow) -> None:
        self.rows.remove(row)
        self.sync()
        self.apply()

    def move(self, index: int, onto: FieldRow, after: bool) -> bool:
        rows = self.all_rows()
        if not 0 <= index < len(rows) or rows[index] is onto:
            return False
        row = rows[index]
        self.rows.remove(row)
        self.rows.insert(row, onto.get_index() + after)
        self.apply()
        return True

    def invalid(self) -> list[str]:
        """Fields showing a value that isn't saved because it's wrong (a date that isn't one)."""
        return [r.key for r in self.all_rows() if r.key == 'date' and r.value() and not DATE.fullmatch(str(r.value()))]

    def apply(self) -> None:
        if self.loading or not self.item:
            return
        fields = []
        for r in self.all_rows():
            v = r.value()
            bad = r.key == 'date' and bool(v) and not DATE.fullmatch(str(v))
            r.mark(bad)
            fields.append((r.key, self.item.get('date') if bad else v))
        fields.append(('projects', self.chips.ids))
        try:
            Session.set_fields(self.item, fields)
        except Problem as e:
            return self.win.toast(str(e))
        self.win.item_changed(self.item['id'])


class Viewer(Gtk.Overlay):
    def __init__(self, win: EditorWindow):
        super().__init__(hexpand=True, vexpand=True)
        self.win, self.shown, self.stream = win, None, None
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.stack.add_named(Adw.StatusPage(icon_name='image-x-generic-symbolic', title='No image chosen',
                                            description='Pick an image in the album, or a file on the strip'), 'empty')
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
        self.video = Gtk.Video()
        self.stack.add_named(self.picture, 'picture')
        self.stack.add_named(self.video, 'video')
        self.set_child(self.stack)
        self.panel = FieldsPanel(win)
        self.panel.set_visible(False)
        self.add_overlay(self.panel)

    def show(self, path: Path | None, item: dict | None, info: str) -> None:
        self.shown = path
        if self.stream:
            self.stream.pause()
            self.video.set_media_stream(None)
            self.stream = None
        if path is not None and not path.exists():
            self.stack.set_visible_child_name('empty')

            async def find():       # a site file the sparse checkout lacks: show it once git has it
                got = await self.win.session.files.get(path)
                if got and self.shown == path:
                    self.show(got, item, info)
            spawn(find())
        elif path is None:
            self.stack.set_visible_child_name('empty')
        elif path.suffix.lower() in VIDEO:
            self.stream = Gtk.MediaFile.new_for_filename(str(path))
            self.stream.set_loop(True)
            self.video.set_media_stream(self.stream)
            self.stream.play()
            self.stack.set_visible_child_name('video')
        else:
            self.picture.set_paintable(None)
            self.stack.set_visible_child_name('picture')

            async def load():
                tex = await load_texture(path)
                if self.shown == path:
                    self.picture.set_paintable(tex)
            spawn(load())
        self.panel.load(item, info)


# ---- the editor window ----

class EditorWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, site: Path, media: dict):
        super().__init__(application=app, default_width=1500, default_height=950)
        self.session, self.album, self.busy = Session(site, media), None, False
        self.images = Images(self.session.files)
        # every poster in one fetch when the checkout lacks them (pulse's is data/ only), before the tiles ask one by one
        spawn(self.session.files.prefetch([i['poster'] for i in self.session.g.items if i.get('poster')]))
        self.title = Adw.WindowTitle(title='Gallery')
        header = Adw.HeaderBar(title_widget=self.title)
        self.save_button = Gtk.Button(label='Save', action_name='win.save', tooltip_text='Encode queued files, write and commit (Ctrl+S)')
        self.save_button.add_css_class('suggested-action')
        header.pack_end(self.save_button)
        publish = Gtk.Button(label='Publish', action_name='win.publish', tooltip_text='Mirror full-size files when a bucket is set up, then push')
        header.pack_end(publish)
        new = Gtk.Button(icon_name='folder-new-symbolic', action_name='win.new-album', tooltip_text='New album (Ctrl+N)')
        header.pack_start(new)
        menu = Gio.Menu()
        menu.append('Add Files…', 'win.open')
        menu.append('Reload from Disk', 'win.reload')
        header.pack_end(Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu, primary=True))

        self.progress = Gtk.ProgressBar(show_text=True)
        self.progress.add_css_class('osd')
        self.progress_bar = Gtk.Revealer(child=self.progress)
        self.strip = Filmstrip(self)
        self.albums = AlbumList(self)
        self.header = AlbumHeader(self)
        self.items = ItemsView(self)
        self.viewer = Viewer(self)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        column.append(self.header)
        column.append(self.items)
        middle = Gtk.ScrolledWindow(child=column, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        inner = Gtk.Paned(start_child=middle, end_child=self.viewer, position=620, shrink_start_child=False,
                          shrink_end_child=False, resize_start_child=False)
        outer = Gtk.Paned(start_child=self.albums, end_child=inner, position=270, shrink_start_child=False,
                          shrink_end_child=False, resize_start_child=False, vexpand=True)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for w in (self.progress_bar, self.strip, Gtk.Separator(), outer):
            body.append(w)
        self.toasts = Adw.ToastOverlay(child=body)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)
        self.actions()
        self.connect('close-request', self.closing)
        self.render()
        self.select_album(next((a for a in self.session.albums if a['id'] == last_album()), None))

    def actions(self) -> None:
        for name, do in [('save', self.save), ('publish', self.publish), ('open', self.open_files), ('reload', self.reload),
                         ('new-album', self.new_album), ('remove', self.remove_selected), ('delete', self.delete_selected),
                         ('thumb', lambda: self.set_cover(True)), ('cover', lambda: self.set_cover(False)),
                         ('first', lambda: self.move_selected(True)), ('last', lambda: self.move_selected(False)),
                         ('album-up', lambda: self.shift_album(-1)), ('album-down', lambda: self.shift_album(1)),
                         ('album-delete', self.delete_album)]:
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', lambda *_, do=do: do())
            self.add_action(a)

    # -- state --

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def fail(self, e: BaseException) -> None:
        if isinstance(e, (Problem, RuntimeError, OSError)):
            confirm(self, 'That didn’t work', GLib.markup_escape_text(str(e)), [('ok', 'OK', None)], lambda _r: None)
        else:
            traceback.print_exception(e)
            self.toast(f'{type(e).__name__}: {e}')

    def current_ids(self) -> list[str]:
        return list(self.album['items']) if self.album else self.session.all_ids()

    def dirty(self) -> None:
        s = self.session
        bits = [f'{len(s.pending)} queued' if s.pending else '', 'unsaved changes' if s.changes() or s.deleted else '']
        self.title.set_subtitle(' · '.join(filter(None, bits)) or str(s.site))
        self.save_button.set_sensitive(s.dirty and not self.busy)
        self.lookup_action('save').set_enabled(s.dirty and not self.busy)
        self.lookup_action('publish').set_enabled(not self.busy)

    def render(self) -> None:
        if self.album is not None and self.album not in self.session.albums:
            self.album = None
        self.albums.render()
        self.header.render(self.album)
        self.items.render()
        self.strip.render()
        self.render_actions()
        self.dirty()

    def select_album(self, album: dict | None) -> None:
        if album is self.album and self.items.tiles:
            return
        self.album = album
        self.header.render(album)
        self.items.render(keep=[])
        self.albums.render()
        self.render_actions()
        self.item_selected([None])

    def render_actions(self) -> None:
        for a in ('thumb', 'cover', 'first', 'last', 'album-up', 'album-down', 'album-delete'):
            self.lookup_action(a).set_enabled(self.album is not None)

    def album_changed(self) -> None:
        """An edit in the album header: refresh its card on the left, keeping focus where you type."""
        def later():
            self.albums.render()
            self.dirty()
            return GLib.SOURCE_REMOVE
        GLib.idle_add(later)

    def item_changed(self, id_: str) -> None:
        if child := self.items.tiles.get(id_):
            self.items.describe(child)
        self.dirty()

    def show_poster(self, pic: Poster, id_: str) -> None:
        s = self.session
        if src := s.source_of(id_):
            return self.images.show(pic, src, True)
        item = s.item(id_) or {}
        p = item.get('poster', '')
        self.images.show(pic, s.site / p if p and '://' not in p else None, False)

    def item_selected(self, ids: list[str | None]) -> None:
        id_ = ids[0]
        s = self.session
        if id_ is None or not (item := s.item(id_)):
            return self.viewer.show(None, None, '')
        if src := s.source_of(id_):
            path, info = src, f'Queued from {src}; encoded when you save'
        else:
            path = s.site / item['src'] if item.get('src') and '://' not in item['src'] else None
            bits = [SHOWN.get(item.get('kind'), item.get('kind')), f'{item.get("w")}×{item.get("h")}',
                    f'{item["duration"]} s' if item.get('duration') else '']
            where = s.holders(id_)
            info = ' · '.join(filter(None, bits)) + (f'\nIn {", ".join(where)}' if where else '\nIn no album')
        self.viewer.show(path, item, info)

    def preview_file(self, path: Path) -> None:
        """A file on the strip: show it, with its fields if it is queued or already in the gallery."""
        s = self.session
        id_ = next((i for i, src in s.sources.items() if src == path), None) or \
            (s.known(self.strip.shas[path]) if path in self.strip.shas else None)
        if id_:
            if child := self.items.tiles.get(id_):
                self.items.flow.unselect_all()
                self.items.flow.select_child(child)
                return
            return self.item_selected([id_])
        self.viewer.show(path, None, '')

    # -- drops --

    def drop(self, kind: str, values: list[str], album: dict | None, before: str | None, onto_album: bool = False) -> bool:
        s = self.session
        if kind == 'file':
            spawn(self.add_files([Path(v) for v in values], album, before), self.fail)
            return True
        if kind == 'item':
            ids = [v for v in values if s.item(v)]
            if album is None:
                if onto_album:
                    return False
                s.order_gallery(ids, before)
            else:
                fresh = [x for x in ids if x not in album['items']]
                s.place(album, fresh if onto_album else ids, None if onto_album else before)
                if onto_album:
                    remember(album['id'])
                    self.toast(f'Added {len(fresh)} to {album.get("title") or album["id"]}' if fresh else 'Already in that album')
            self.items.render()
            self.albums.render()
            self.strip.render()
            self.dirty()
            return True
        if kind == 'album' and onto_album:
            if album is None or values[0] == album['id']:
                return False
            s.move_album(values[0], album['id'])
            self.albums.render()
            self.dirty()
            return True
        return False

    async def add_files(self, paths: list[Path], album: dict | None, before: str | None) -> None:
        paths = media_files(paths)
        if not paths:
            return self.toast('No image or video files in that')
        self.strip.add(paths)
        ids, again = [], 0
        for p in paths:
            sha = self.strip.shas.get(p) or await asyncio.to_thread(file_sha, p)
            self.strip.shas[p] = sha
            id_, new = self.session.queue(p, sha)
            again += not new
            ids.append(id_)
        if album is not None:
            self.session.place(album, ids, before)
            remember(album['id'])
        n = len(ids) - again
        where = f' for {album.get("title") or album["id"]}' if album else ''
        self.toast(f'{n} queued{where}' + (f'; {again} already in the gallery' if again else ''))
        self.items.render(keep=ids)
        self.albums.render()
        self.header.recount()
        self.strip.render()
        self.dirty()

    # -- image actions --

    def remove_selected(self) -> None:
        ids = self.items.selected()
        if not ids:
            return
        if self.album is None:
            return self.delete_selected()
        self.session.take_out(self.album, ids)
        self.after_change()

    def delete_selected(self) -> None:
        ids = self.items.selected()
        if not ids:
            return
        saved = [x for x in ids if not self.session.is_pending(x)]
        body = (f'{len(saved)} image{"s" * (len(saved) != 1)} leave every album and the site, with their web copies, when you save. '
                'Full-size masters stay.' if saved else 'The queued files are dropped from the queue.')

        def done(r):
            if r == 'delete':
                self.session.delete(ids)
                self.after_change()
        confirm(self, f'Delete {len(ids)} image{"s" * (len(ids) != 1)}?', body,
                [('cancel', 'Cancel', None), ('delete', 'Delete', 'destructive')], done)

    def after_change(self) -> None:
        self.items.render(keep=[])
        self.albums.render()
        self.strip.render()
        self.header.render(self.album)
        self.item_selected([None])
        self.dirty()

    def set_cover(self, thumb: bool) -> None:
        ids, a = self.items.selected(), self.album
        if not ids or a is None:
            return
        if thumb:
            a['thumb'] = ids[0]
        else:
            cover = a['cover'] if isinstance(a.get('cover'), list) else []
            a['cover'] = cover + [x for x in ids if x not in cover]
        self.header.render(a)
        self.albums.render()
        self.dirty()

    def move_selected(self, first: bool) -> None:
        ids, a = self.items.selected(), self.album
        if ids and a is not None:
            self.session.place(a, ids, a['items'][0] if first and a['items'] else None)
            self.items.render(keep=ids)
            self.dirty()

    # -- album actions --

    def new_album(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class('boxed-list')
        title = Adw.EntryRow(title='Title')
        rows.append(title)
        box.append(rows)
        desc = text_view('', lambda _t: None, lines=3)
        box.append(label('Description (markdown, optional)', 'caption', 'dim'))
        box.append(desc)
        d = Adw.AlertDialog(heading='New Album', extra_child=box)
        d.add_response('cancel', 'Cancel')
        d.add_response('create', 'Create')
        d.set_response_appearance('create', Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response('create')
        d.set_close_response('cancel')
        title.connect('entry-activated', lambda *_: d.close() or self.create_album(title, desc))

        def done(_d, r):
            if r == 'create':
                self.create_album(title, desc)
        d.connect('response', done)
        d.present(self)
        title.grab_focus()

    def create_album(self, title: Adw.EntryRow, desc: Gtk.ScrolledWindow) -> None:
        b = desc.view.get_buffer()
        try:
            album = self.session.new_album(title.get_text().strip(), b.get_text(b.get_start_iter(), b.get_end_iter(), False))
        except Problem as e:
            return self.toast(str(e))
        remember(album['id'])
        self.select_album(album)
        self.dirty()

    def shift_album(self, by: int) -> None:
        if not (a := self.album):
            return
        albums = self.session.albums
        i = albums.index(a)
        j = max(0, min(len(albums) - 1, i + by))
        albums.insert(j, albums.pop(i))
        self.albums.render()
        self.dirty()

    def delete_album(self) -> None:
        if not (a := self.album):
            return

        def done(r):
            if r == 'delete':
                self.session.delete_album(a)
                self.select_album(None)
                self.strip.render()
                self.dirty()
        confirm(self, f'Delete the album “{GLib.markup_escape_text(a.get("title") or a["id"])}”?',
                'Its images stay in the gallery; queued files only in this album are dropped.',
                [('cancel', 'Cancel', None), ('delete', 'Delete Album', 'destructive')], done)

    # -- files, saving, publishing --

    def open_files(self) -> None:
        filt = Gtk.FileFilter(name='Images and videos')
        filt.add_mime_type('image/*')
        filt.add_mime_type('video/*')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)

        def done(dialog, result):
            try:
                files = dialog.open_multiple_finish(result)
            except GLib.Error:
                return
            self.strip.add([Path(f.get_path()) for f in files if f.get_path()])
        Gtk.FileDialog(title='Add files to the strip', filters=filters).open_multiple(self, None, done)

    def set_busy(self, busy: bool, text: str = '') -> None:
        self.busy = busy
        self.progress_bar.set_reveal_child(busy)
        self.progress.set_text(text)
        self.progress.set_fraction(0)
        self.dirty()

    def progress_to(self, done: int, total: int, name: str) -> None:
        self.progress.set_fraction(done / total if total else 1)
        self.progress.set_text(f'Encoding {done} of {total}' + (f': {name}' if name else '') if total else 'Saving…')

    def save(self, force: bool = False, then: Callable[[], None] | None = None) -> None:
        if self.busy:
            return
        if bad := self.viewer.panel.invalid():
            return self.toast(f'Fix the {", ".join(bad)} of {self.viewer.panel.item["id"]} first: YYYY, YYYY-MM or YYYY-MM-DD')
        if (a := self.album) and a.get('date') and not DATE.fullmatch(a['date']):
            return self.toast('Fix the album date first: YYYY, YYYY-MM or YYYY-MM-DD')

        async def run():
            self.set_busy(True, 'Saving…')
            try:
                out = await self.session.save(self.progress_to, force=force)
            except Conflict:
                self.set_busy(False)
                return confirm(self, 'The gallery changed on disk',
                               'data/gallery.json was changed by something else since this window read it. Overwrite it with '
                               'yours, or reload it and lose your edits here?',
                               [('cancel', 'Cancel', None), ('reload', 'Reload', 'destructive'), ('overwrite', 'Overwrite', 'suggested')],
                               lambda r: self.reload(True) if r == 'reload' else self.save(True, then) if r == 'overwrite' else None)
            except BaseException:
                self.set_busy(False)
                self.render()
                raise
            self.set_busy(False)
            self.render()
            self.toast(' · '.join(out))
            if then:
                then()
        spawn(run(), self.fail)

    def publish(self) -> None:
        if self.session.dirty:
            return confirm(self, 'Save first?', 'Publishing sends what is saved; your edits here are not saved yet.',
                           [('cancel', 'Cancel', None), ('save', 'Save and Publish', 'suggested')],
                           lambda r: r == 'save' and self.save(then=self.publish))

        async def run():
            self.set_busy(True, 'Publishing…')
            self.progress.pulse()
            try:
                await self.session.publish(lambda text: (self.progress.set_text(text), self.progress.pulse()))
            finally:
                self.set_busy(False)
                self.render()
            self.toast('Published')
        spawn(run(), self.fail)

    def reload(self, sure: bool = False) -> None:
        if self.session.dirty and not sure:
            return confirm(self, 'Reload and lose your edits?', 'Queued files go back to the strip, unqueued.',
                           [('cancel', 'Cancel', None), ('reload', 'Reload', 'destructive')], lambda r: r == 'reload' and self.reload(True))
        keep = self.album['id'] if self.album else None
        self.session.load()
        self.album = next((a for a in self.session.albums if a['id'] == keep), None)
        self.render()
        self.item_selected([None])

    def closing(self, _w) -> bool:
        if self.busy:
            self.toast('Wait for the save to finish')
            return True
        if not self.session.dirty:
            return False
        confirm(self, 'Save changes before closing?', 'Unsaved edits and queued files are lost otherwise.',
                [('cancel', 'Cancel', None), ('discard', 'Discard', 'destructive'), ('save', 'Save', 'suggested')],
                lambda r: self.session.load() or self.destroy() if r == 'discard' else self.save(then=self.destroy) if r == 'save' else None)
        return True


# ---- the send wizard ----

class SendWindow(Adw.ApplicationWindow):
    """Pick an album, or name a new one; the files are encoded into it and committed."""

    def __init__(self, app: App, site: Path, media: dict, files: list[Path]):
        super().__init__(application=app, title='Send to Gallery', default_width=620, default_height=720)
        self.app, self.site, self.media, self.files = app, site, media, files
        self.session = Session(site, media)
        self.images = Images(self.session.files)
        covers = [self.session.item(a['items'][0]) or {} for a in self.session.albums if a['items']]
        spawn(self.session.files.prefetch([c['poster'] for c in covers if c.get('poster')]))
        self.nav = Adw.NavigationView()
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)
        self.nav.add(self.choose_page())

    def page(self, title: str, content: Gtk.Widget, end: Gtk.Widget | None = None, start: Gtk.Widget | None = None,
             back: bool = True) -> Adw.NavigationPage:
        header = Adw.HeaderBar(show_back_button=back)
        if start:
            header.pack_start(start)
        if end:
            header.pack_end(end)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(header)
        return Adw.NavigationPage(title=title, child=view, can_pop=back)

    def choose_page(self) -> Adw.NavigationPage:
        page = Adw.PreferencesPage()
        n = len(self.files)
        files = Adw.PreferencesGroup(title=f'{n} file{"s" * (n != 1)}')
        strip = Gtk.FlowBox(orientation=Gtk.Orientation.VERTICAL, min_children_per_line=1, max_children_per_line=1,
                            selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, halign=Gtk.Align.START)
        for f in self.files:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            pic = poster(110, 84)
            self.images.show(pic, f, True)
            box.append(pic)
            box.append(label(f.name, 'caption', max_width_chars=13, width_chars=13, ellipsize=Pango.EllipsizeMode.MIDDLE))
            box.set_tooltip_text(str(f))
            strip.append(box)
        files.add(Gtk.ScrolledWindow(child=strip, vscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=120))
        page.add(files)

        where = Adw.PreferencesGroup(title='Album')
        self.which = Adw.ToggleGroup()
        self.which.add(Adw.Toggle(name='existing', label='Existing'))
        self.which.add(Adw.Toggle(name='new', label='New'))
        where.set_header_suffix(self.which)
        self.stack = Gtk.Stack(vhomogeneous=False, transition_type=Gtk.StackTransitionType.CROSSFADE)
        existing = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        existing.add_css_class('boxed-list')
        self.checks, group, last = {}, None, last_album()
        for a in self.session.albums:
            r = Adw.ActionRow(title=GLib.markup_escape_text(a.get('title') or a['id']),
                              subtitle=GLib.markup_escape_text(' · '.join(filter(None, [a['id'], f'{len(a["items"])} images', a.get('date')]))))
            check = Gtk.CheckButton(group=group, valign=Gtk.Align.CENTER)
            group = group or check
            r.add_prefix(check)
            pic = poster(40)
            if (ids := a['items'][:1]):
                item = self.session.item(ids[0]) or {}
                if item.get('poster'):
                    self.images.show(pic, self.site / item['poster'], False)
            r.add_prefix(pic)
            r.set_activatable_widget(check)
            existing.append(r)
            self.checks[a['id']] = check
        if self.checks:
            self.checks.get(last, next(iter(self.checks.values()))).set_active(True)
        fresh = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class('boxed-list')
        self.new_title = Adw.EntryRow(title='Name')
        self.new_id = Adw.EntryRow(title='Address (#gallery/…)')
        self.id_edited = False
        self.new_title.connect('changed', lambda e: self.id_edited or self.set_id(slug(e.get_text()) if e.get_text().strip() else ''))
        self.new_id.connect('changed', lambda e: setattr(self, 'id_edited', self.id_edited or e.get_text() != getattr(self, 'auto_id', '')))
        rows.append(self.new_title)
        rows.append(self.new_id)
        fresh.append(rows)
        fresh.append(label('Description (markdown, optional)', 'caption', 'dim'))
        self.new_desc = text_view('', lambda _t: None, lines=5)
        fresh.append(self.new_desc)
        self.stack.add_named(existing if self.checks else Adw.StatusPage(title='No albums yet', icon_name='folder-symbolic'), 'existing')
        self.stack.add_named(fresh, 'new')
        self.which.connect('notify::active-name', lambda g, _p: self.stack.set_visible_child_name(g.get_active_name()))
        self.which.set_active_name('existing' if self.checks else 'new')
        self.stack.set_visible_child_name(self.which.get_active_name())
        where.add(self.stack)
        page.add(where)

        send = Gtk.Button(label='Send')
        send.add_css_class('suggested-action')
        send.connect('clicked', lambda *_: self.send())
        cancel = Gtk.Button(label='Cancel')
        cancel.connect('clicked', lambda *_: self.close())
        return self.page('Send to Gallery', page, send, cancel, back=False)

    def set_id(self, text: str) -> None:
        self.auto_id = text
        self.new_id.set_text(text)

    def send(self) -> None:
        self.session.load()
        if self.which.get_active_name() == 'new':
            b = self.new_desc.view.get_buffer()
            title = self.new_title.get_text().strip()
            if not title:
                return self.toasts.add_toast(Adw.Toast(title='Give the new album a name'))
            try:
                album = self.session.new_album(title, b.get_text(b.get_start_iter(), b.get_end_iter(), False),
                                               self.new_id.get_text().strip() or None)
            except Problem as e:
                return self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(str(e))))
        else:
            chosen = next((k for k, c in self.checks.items() if c.get_active()), None)
            if not chosen:
                return self.toasts.add_toast(Adw.Toast(title='Pick an album'))
            album = self.session.album(chosen)
        self.progress = Gtk.ProgressBar(show_text=True, valign=Gtk.Align.CENTER, margin_start=48, margin_end=48)
        self.status = Adw.StatusPage(icon_name='folder-pictures-symbolic', title=f'Sending to {GLib.markup_escape_text(album.get("title") or album["id"])}',
                                     child=self.progress)
        self.nav.push(self.page('Sending', self.status, back=False))
        spawn(self.run(album), self.failed)

    async def run(self, album: dict) -> None:
        s, ids, again = self.session, [], 0
        self.progress.set_text('Reading files…')
        for n, f in enumerate(self.files, 1):
            id_, new = s.queue(f, await asyncio.to_thread(file_sha, f))
            ids.append(id_)
            again += not new
            self.progress.set_fraction(n / len(self.files) / 10)
        s.place(album, [x for x in ids if x not in album['items']])
        out = await s.save(lambda d, t, name: (self.progress.set_fraction(0.1 + 0.9 * d / t if t else 1),
                                                  self.progress.set_text(f'Encoding {d} of {t}' + (f': {name}' if name else ''))))
        remember(album['id'])
        self.done(album, len(ids) - again, again, 'committed' in out)

    def done(self, album: dict, new: int, again: int, committed: bool) -> None:
        name = GLib.markup_escape_text(album.get('title') or album['id'])
        bits = [f'{new} new image{"s" * (new != 1)}', f'{again} already in the gallery' if again else '',
                'committed' if committed else 'saved, not committed']
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        for text, do, style in (('Close', self.close, None), ('Open Editor', self.open_editor, None),
                                ('Publish', lambda: self.publish(status), 'suggested-action')):
            b = Gtk.Button(label=text)
            b.add_css_class('pill')
            if style:
                b.add_css_class(style)
            b.connect('clicked', lambda *_, do=do: do())
            buttons.append(b)
        status = Adw.StatusPage(icon_name='emblem-ok-symbolic', title=f'Sent to {name}',
                                description=' · '.join(filter(None, bits)), child=buttons)
        self.nav.push(self.page('Done', status, back=False))

    def publish(self, status: Adw.StatusPage) -> None:
        status.get_child().set_sensitive(False)
        status.set_description('Publishing…')

        async def run():
            await self.session.publish(lambda text: status.set_description(GLib.markup_escape_text(text)))
            status.set_title('Published')
            status.get_child().set_sensitive(True)
        spawn(run(), lambda e: (status.set_description(GLib.markup_escape_text(f'Publishing failed: {e}')),
                                status.get_child().set_sensitive(True)))

    def open_editor(self) -> None:
        self.app.editor(self.site, self.media, []).present()
        self.close()

    def failed(self, e: BaseException) -> None:
        if not isinstance(e, (Problem, RuntimeError, OSError)):
            traceback.print_exception(e)
        back = Gtk.Button(label='Back', halign=Gtk.Align.CENTER)
        back.add_css_class('pill')
        back.connect('clicked', lambda *_: self.restart())
        self.nav.push(self.page('Not sent', Adw.StatusPage(icon_name='dialog-error-symbolic', title='Not sent',
                                                           description=GLib.markup_escape_text(str(e)), child=back), back=False))

    def restart(self) -> None:
        self.session.load()
        self.nav.replace([self.choose_page()])


# ---- the application ----

class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.editors: dict[Path, EditorWindow] = {}

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        display = Gdk.Display.get_default()
        Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(display).add_search_path(str(ICONS))     # before sitekitctl install copies them
        Gtk.Window.set_default_icon_name('sitekit-gallery')
        for action, keys in (('win.save', ['<Control>s']), ('win.open', ['<Control>o']), ('win.new-album', ['<Control>n']),
                             ('window.close', ['<Control>w', '<Control>q'])):
            self.set_accels_for_action(action, keys)

    def editor(self, site: Path, media: dict, files: list[Path]) -> EditorWindow:
        win = self.editors.get(site)
        if win is None or win not in self.get_windows():
            win = self.editors[site] = EditorWindow(self, site, media)
        win.strip.add(files)
        return win

    def ask_files(self, site: Path, media: dict) -> None:
        """Send to Gallery started with no files (from the app grid): ask for them, then go on."""
        filt = Gtk.FileFilter(name='Images and videos')
        filt.add_mime_type('image/*')
        filt.add_mime_type('video/*')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        self.hold()       # no window is open while the dialog is up

        def done(dialog, result):
            self.release()
            try:
                chosen = dialog.open_multiple_finish(result)
            except GLib.Error:
                return
            if files := media_files(Path(f.get_path()) for f in chosen if f.get_path()):
                SendWindow(self, site, media, files).present()
        Gtk.FileDialog(title='Send to Gallery', filters=filters).open_multiple(None, None, done)

    def do_command_line(self, line: Gio.ApplicationCommandLine) -> int:
        mode, site, *names = line.get_arguments()[1:]
        site = Path(site)
        media = load_toml(site / 'site.toml').get('media', {})
        files = media_files(Path(line.get_cwd() or '.') / n for n in names)
        if mode == 'send':
            if files:
                SendWindow(self, site, media, files).present()
            else:
                self.ask_files(site, media)
        else:
            self.editor(site, media, files).present()
        return 0


def main(mode: str, site: Path, files: list[str]) -> int:
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)    # the policy API is deprecated in 3.14; PyGObject still uses it
        from gi.events import GLibEventLoopPolicy
        asyncio.set_event_loop_policy(GLibEventLoopPolicy())
    return App().run(['sitekit-gallery', mode, str(site.resolve()), *(str(Path(f).resolve()) for f in files)])


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], Path(sys.argv[2]), sys.argv[3:]))
