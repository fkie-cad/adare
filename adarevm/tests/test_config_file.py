"""The settings the host leaves for the agent in config.json."""

import json

import pytest

from adarevm.main import load_config


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig'])
def test_settings_are_read_with_and_without_a_byte_order_mark(tmp_path, encoding):
    """PowerShell writes one; the agent then ran without its token and tool paths."""
    (tmp_path / 'config.json').write_text(json.dumps({'agent_token': 't'}), encoding=encoding)
    assert load_config(str(tmp_path)) == {'agent_token': 't'}


def test_a_broken_settings_file_is_an_error_in_the_log(tmp_path, caplog):
    (tmp_path / 'config.json').write_text('{')
    assert load_config(str(tmp_path)) == {}
    assert 'Failed to load config' in caplog.text
