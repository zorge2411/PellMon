"""The About page describes PellMon, its menu pages, Home Assistant and the credits."""
import os
import re

from mako.lookup import TemplateLookup

from Pellmonweb.appversion import get_version

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..'))
HTML = os.path.join(REPO, 'src', 'Pellmonweb', 'html')


def _render(username=None):
    lookup = TemplateLookup(directories=[HTML], input_encoding='utf-8')
    return lookup.get_template('about.html').render(
        username=username, webroot='', version=get_version())


def test_about_keeps_version_block():
    out = _render()
    assert '<h3>Version</h3>' in out
    assert get_version() in out


def test_about_has_key_sections():
    out = _render()
    for heading in ('What is PellMon', 'The menu pages', 'Home Assistant',
                    'Credits and license'):
        assert heading in out
    for page in ('Consumption', 'Parameters', 'View log', 'Settings',
                 'Home Assistant', 'Weather', 'Backup', 'Login'):
        assert '<dt>%s</dt>' % page in out


def test_about_credits_and_links():
    out = _render()
    assert 'Anders Nylund' in out
    assert 'GNU General Public License' in out
    assert 'https://github.com/zorge2411/PellMon' in out
    assert 'https://github.com/motoz/PellMon' in out


def test_about_has_no_addresses_or_secrets():
    out = _render()
    assert not re.search(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', out)
    assert 'password:' not in out.lower()
