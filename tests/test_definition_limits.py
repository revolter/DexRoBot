"""Offline regressions for Telegram's linked-definition message budget."""

import importlib
from argparse import Namespace

import lxml.html
import pytest


@pytest.fixture
def utils(tmp_path, monkeypatch):
    # The legacy database module initializes a SQLite file in the working directory.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module('utils')


def make_definition(utils, text, links):
    raw = {'id': 1, 'sourceName': 'Source', 'userNick': 'Editor',
           'htmlRep': f'<i>{text}</i>'}
    return utils.get_parsed_definition(
        raw, 'https://example.test/definition', links, Namespace(debug=False),
        'exampledictionarybot', '<b>Header</b>\n', '\n<i>End</i>',
    ).html


def test_long_linked_definition_keeps_markup_within_preparse_limit(utils):
    text = 'cuvânt ' * 530
    linked = make_definition(utils, text, True)
    plain = make_definition(utils, text, False)

    assert len(linked.encode('utf-8')) <= 32768
    root = lxml.html.fragment_fromstring(linked, create_parent=True)
    assert 0 < len(root.xpath('.//a[starts-with(@href,"https://telegram.me/")]')) < 530
    assert '…' in root.text_content()
    assert root.text_content().endswith('End')
    plain_text = lxml.html.fragment_fromstring(plain, create_parent=True).text_content()
    assert plain_text.count('cuvânt') == 530
    assert '…' not in plain_text


def test_short_linked_definition_keeps_every_word(utils):
    linked = make_definition(utils, 'cuvânt bun', True)
    root = lxml.html.fragment_fromstring(linked, create_parent=True)
    links = root.xpath('.//a[starts-with(@href,"https://telegram.me/")]')
    assert [link.text_content() for link in links] == ['cuvânt', 'bun']
    assert '…' not in linked
