"""The contract files load through libyaml with exactly the result of the playbook loader."""

import pytest
import yaml

from adare.backend.testfunction import contract
from adare.backend.testfunction.catalog import PACKAGE_APPDATA
from adarelib.testset.yaml.customloader import get_custom_loader

pytestmark = pytest.mark.unit

FILES = sorted(PACKAGE_APPDATA.glob(f'*/{contract.CONTRACT_FILE}'))


def _reference_display(node):
    """How a scalar was displayed before: written back to YAML and read again."""
    if node.tag.startswith('!'):
        return yaml.serialize(node, width=1000).strip()
    if isinstance(node, yaml.MappingNode):
        return {k.value: _reference_display(v) for k, v in node.value}
    if isinstance(node, yaml.SequenceNode):
        return [_reference_display(v) for v in node.value]
    return yaml.safe_load(yaml.serialize(node))


def test_there_are_contract_files():
    assert len(FILES) >= 10


@pytest.mark.skipif(not hasattr(yaml, 'CSafeLoader'), reason='PyYAML was built without libyaml')
def test_contracts_are_parsed_with_libyaml():
    assert issubclass(contract._yaml_loader(), yaml.CSafeLoader)


@pytest.mark.parametrize('path', FILES, ids=lambda path: path.parent.name)
def test_the_result_is_the_one_of_the_playbook_loader(path, monkeypatch):
    fast = repr(contract.read_contract_file(path))

    monkeypatch.setattr(contract, '_yaml_loader', get_custom_loader)
    monkeypatch.setattr(contract, '_display', _reference_display)

    assert repr(contract.read_contract_file(path)) == fast


@pytest.mark.parametrize(
    'text',
    ['a: 1', 'a: "1"', 'a: ~', 'a: 2026-01-02', 'a: 1.5', 'a: yes', "a: ''", 'a: [1, {b: !re "x+"}]', 'a: 0x1F'],
)
def test_scalars_are_displayed_as_plain_data(text):
    node = yaml.compose(text, Loader=contract._yaml_loader())

    assert contract._display(node) == _reference_display(node)


@pytest.mark.parametrize('text', ['a: [', 'functions: {f: {examples: [{title: t, parameter: {x: !nope 1}}]}}'])
def test_invalid_yaml_is_a_contract_error(tmp_path, text):
    path = tmp_path / contract.CONTRACT_FILE
    path.write_text(text, encoding='utf-8')

    with pytest.raises(contract.ContractError, match=contract.CONTRACT_FILE):
        contract.read_contract_file(path)
