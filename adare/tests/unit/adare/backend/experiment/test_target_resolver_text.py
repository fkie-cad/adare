"""Text targets without a strategy: the exact line wins over one that only contains the text."""

import pytest

from adare.backend.experiment import target_resolver as tr
from adare.backend.experiment.execution.base import serialize_target
from adare.types.actions import converter
from adare.types.playbook import Target, TextMatchConfig, TopLeftStrategy

pytestmark = pytest.mark.unit


async def _clicked(tmp_path, monkeypatch, lines, **target):
    resolver = tr.MCPTargetResolver(tmp_path)

    async def call_tool(tool, params):
        assert tool == 'find_text'
        locations = [{'text': text, 'location': {'x': 100, 'y': 20 * (row + 1)}} for row, text in enumerate(lines)]
        return {'locations': locations, 'confidences': [0.99] * len(lines)}

    monkeypatch.setattr(resolver.mcp_client, 'call_tool', call_tool)
    target = Target(**target)
    match = await resolver.resolve_target(target, 'c2NyZWVu')
    return target, match


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('lines', 'text', 'clicked'),
    [
        (['Open Recent', 'Open'], 'Open', 'Open'),
        (['Notebook', ' ok '], 'OK', ' ok '),
        (['Bookmarks bar', '> Bookmarks'], 'Bookmarks', '> Bookmarks'),
        (['> Open', 'Open'], 'Open', 'Open'),
        (['Reopen', 'Open Recent'], 'Open', 'Reopen'),  # as before: no such line, the top left one
    ],
)
async def test_the_exact_line_wins(tmp_path, monkeypatch, lines, text, clicked):
    _, match = await _clicked(tmp_path, monkeypatch, lines, text=text)
    assert match.text == clicked


@pytest.mark.asyncio
@pytest.mark.parametrize('more', [{'strategy': TopLeftStrategy()}, {'text_match': TextMatchConfig(mode='regex')}])
async def test_what_the_playbook_asks_for_stays(tmp_path, monkeypatch, more):
    _, match = await _clicked(tmp_path, monkeypatch, ['Open Recent', 'Open'], text='Open', **more)
    assert match.text == 'Open Recent'


@pytest.mark.asyncio
async def test_a_target_can_be_stored_after_its_use(tmp_path, monkeypatch):
    target, _ = await _clicked(tmp_path, monkeypatch, ['Open'], text='Open')
    assert converter.structure(serialize_target(target), Target).text == 'Open'
