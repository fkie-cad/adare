"""What runs tell about the agent inside a VM image."""

import pytest

from adare.backend.experiment import image_agent

NOW = {'adarelib': '0.3.0+gaaa', 'adarevm': '0.2.0+gbbb'}
LATER = {'adarelib': '0.3.0+gccc', 'adarevm': '0.2.0+gbbb'}


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(image_agent, '_path', lambda: tmp_path / 'image_agents.json')
    return tmp_path


def test_unknown_until_a_run_told():
    assert image_agent.is_outdated('hash', NOW) is None


def test_an_image_with_the_current_agent():
    image_agent.record('hash', NOW, current=True)

    assert image_agent.is_outdated('hash', NOW) is False
    assert image_agent.is_outdated('hash', LATER) is True  # ADARE moved on, the image did not


def test_an_image_without_the_current_agent():
    image_agent.record('hash', NOW, current=False)

    assert image_agent.is_outdated('hash', NOW) is True
    assert image_agent.is_outdated('hash', LATER) is None  # which version it holds was never noted


def test_an_unreadable_note_counts_as_unknown_and_is_replaced(state):
    (state / 'image_agents.json').write_text('{ broken')

    assert image_agent.is_outdated('hash', NOW) is None
    image_agent.record('hash', NOW, current=False)
    assert image_agent.is_outdated('hash', NOW) is True
    assert [p.name for p in state.iterdir()] == ['image_agents.json']


def test_nothing_is_noted_without_wheels_or_hash(state):
    image_agent.record('hash', {}, current=False)
    image_agent.record(None, NOW, current=False)

    assert list(state.iterdir()) == []
