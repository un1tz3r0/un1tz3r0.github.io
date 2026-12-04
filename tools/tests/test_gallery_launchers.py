import shutil
import subprocess
from pathlib import Path

import pytest

from sitekit import __main__ as cli
from sitekit import manage, pulse


def launchers(tmp_path):
    rt = manage.Runtime(Path('/opt/py/bin/python'), Path('/opt/tools'))
    return {p.name: text for p, text in manage.files(rt, 3600).items() if p.name.startswith('sitekit-gallery')}


def test_launchers_open_pulses_checkout_with_the_files_given(tmp_path):
    got = launchers(tmp_path)
    assert set(got) == {'sitekit-gallery.desktop', 'sitekit-gallery-send.desktop'}
    for name, verb in (('sitekit-gallery.desktop', 'editor'), ('sitekit-gallery-send.desktop', 'send')):
        text = got[name]
        assert f'-m sitekit gallery {verb} --pulse %F\n' in text
        assert 'Icon=sitekit-gallery\n' in text and f'StartupWMClass={manage.GALLERY_ID}\n' in text
        assert 'image/jpeg;' in text and 'video/mp4;' in text and 'inode/directory;' in text


def test_launchers_name_the_gallery_apps_id():
    gallery_app = pytest.importorskip('sitekit.gallery_app')     # needs PyGObject with GTK 4
    assert gallery_app.APP_ID == manage.GALLERY_ID


@pytest.mark.skipif(not shutil.which('desktop-file-validate'), reason='needs desktop-file-utils')
def test_launchers_are_valid_desktop_files(tmp_path):
    for name, text in launchers(tmp_path).items():
        (tmp_path / name).write_text(text)
        r = subprocess.run(['desktop-file-validate', str(tmp_path / name)], capture_output=True, text=True)
        assert r.returncode == 0 and not r.stdout.strip(), r.stdout


def test_the_icon_ships_with_the_package():
    rt = manage.Runtime(Path('/opt/py/bin/python'), Path(__file__).resolve().parent.parent)
    assert any(dst.name == 'sitekit-gallery.svg' for _, dst in rt.icons)


@pytest.fixture
def checkouts(tmp_path, monkeypatch):
    here, theirs = tmp_path / 'here', tmp_path / 'pulse-site'
    for d in (here / 'deep', theirs):
        d.mkdir(parents=True)
    (here / 'site.toml').write_text('')
    (theirs / 'site.toml').write_text('')
    config = tmp_path / 'pulse.toml'
    config.write_text(f'site = "{theirs}"\n')
    monkeypatch.setattr(pulse, 'CONFIG', config)
    monkeypatch.delenv('SITEKIT_SITE', raising=False)
    return here, theirs


def site_for(argv):
    return cli.gallery_site(cli.parser().parse_args(argv))


def test_gallery_windows_pick_a_checkout(checkouts, tmp_path, monkeypatch):
    here, theirs = checkouts
    monkeypatch.chdir(here / 'deep')
    assert site_for(['gallery', 'editor']) == here                     # the checkout you're in
    assert site_for(['gallery', 'editor', '--pulse']) == theirs         # what the launchers say
    assert site_for(['--site', str(theirs), 'gallery', 'send', 'x.jpg']) == theirs
    monkeypatch.chdir(tmp_path)
    assert site_for(['gallery', 'send']) == theirs                      # in no checkout: pulse's


def test_a_missing_pulse_checkout_says_so(checkouts, tmp_path, monkeypatch):
    _, theirs = checkouts
    (theirs / 'site.toml').unlink()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match='has no site.toml'):
        site_for(['gallery', 'editor'])
