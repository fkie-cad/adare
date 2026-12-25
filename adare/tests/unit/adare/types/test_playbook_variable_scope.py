"""Which variables a playbook defines and uses, including save_variable and loop bodies."""

import logging

import pytest

from adare.types.playbook import parse_playbook
from adare.types.playbook_validators import (
    FilterValidator,
    ValidationResult,
    VariableDefinitionValidator,
    VariableUsageValidator,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def validate(tmp_path):
    """Parse a playbook (which raises on a validation error) and return the variable check's result."""

    def run(text: str) -> ValidationResult:
        path = tmp_path / 'playbook.yml'
        path.write_text(text, encoding='utf-8')
        playbook = parse_playbook(path)
        usage = VariableUsageValidator()
        result = ValidationResult()
        for validator in (usage, VariableDefinitionValidator(usage), FilterValidator(usage)):
            result.merge(validator.validate(playbook))
        assert result.errors == []
        return result

    return run


SAVE_VARIABLE = """
actions:
  - save_variable: {name: greeting, value: hello}
  - command: {command: "echo {{greeting}}"}
"""

STOP_ON_SAVED_VARIABLE = """
actions:
  - save_variable: {name: done, value: true}
  - stop: {condition: {variable: done, equals: true}}
"""

SAVED_IN_A_BLOCK = """
actions:
  - block:
      actions:
        - save_variable: {name: greeting, value: hello}
  - command: {command: "echo {{greeting}}"}
"""

SAVED_IN_A_LOOP = """
actions:
  - loop:
      times: 2
      actions:
        - save_timestamp: {variable: stamp}
        - command: {command: hostname, capture: {variable: host}}
        - block:
            actions:
              - save_variable: {name: nested, value: x}
  - command: {command: "echo {{stamp}} {{host}} {{nested}}"}
"""

TEMPLATED_NAMES = """
actions:
  - loop:
      times: 3
      actions:
        - save_variable: {name: "var_{{index}}", value: "value_{{index}}"}
  - command: {command: "echo {{var_0}} {{var_2}}"}
"""

LOOP_VARIABLES = """
variables:
  names: {type: list, value: [a, b]}
actions:
  - loop:
      items: "{{names}}"
      item_var: name
      actions:
        - command: {command: "echo {{name}} {{index}} {{total}}"}
        - loop:
            times: 2
            actions:
              - command: {command: "echo {{name}} {{index}}"}
  - loop:
      items: [a, b]
      actions:
        - command: {command: "echo {{item}}"}
"""


@pytest.mark.parametrize(
    'text',
    [SAVE_VARIABLE, STOP_ON_SAVED_VARIABLE, SAVED_IN_A_BLOCK, SAVED_IN_A_LOOP, TEMPLATED_NAMES, LOOP_VARIABLES],
    ids=['save_variable', 'stop', 'block', 'loop', 'templated-names', 'loop-variables'],
)
def test_a_playbook_that_defines_its_variables_loads_without_warnings(validate, text):
    assert validate(text).warnings == []


@pytest.mark.parametrize(
    ('actions', 'name'),
    [
        ('- command: {command: "echo {{typo}}"}', 'typo'),
        ('- block: {actions: [{command: {command: "echo {{typo}}"}}]}', 'typo'),
        # Loop variables end with the loop.
        ('- loop: {times: 2, actions: [{idle: {duration: 1}}]}\n  - command: {command: "echo {{index}}"}', 'index'),
        ('- save_variable: {name: "var_{{adare_os}}", value: 1}\n  - command: {command: "echo {{other}}"}', 'other'),
    ],
    ids=['top-level', 'block', 'after-the-loop', 'other-prefix'],
)
def test_an_undefined_variable_outside_a_loop_is_an_error(tmp_path, actions, name):
    path = tmp_path / 'playbook.yml'
    path.write_text(f'actions:\n  {actions}\n', encoding='utf-8')

    with pytest.raises(ValueError, match=f"Variable '{name}' is used but not defined"):
        parse_playbook(path)


@pytest.mark.parametrize(
    ('text', 'name'),
    [
        ('- loop: {times: 2, actions: [{command: {command: "echo {{typo}}"}}]}', 'typo'),
        ('- loop: {times: 2, actions: [{block: {actions: [{command: {command: "echo {{typo}}"}}]}}]}', 'typo'),
        ('- loop: {items: "{{typo}}", actions: [{idle: {duration: 1}}]}', 'typo'),
        # `times` loops have no item; a renamed item is not called `item`.
        ('- loop: {times: 2, actions: [{command: {command: "echo {{item}}"}}]}', 'item'),
        ('- loop: {items: [a], item_var: name, actions: [{command: {command: "echo {{item}}"}}]}', 'item'),
    ],
    ids=['body', 'block-in-loop', 'items', 'item-in-times-loop', 'renamed-item'],
)
def test_an_undefined_variable_inside_a_loop_is_a_warning(validate, text, name):
    (warning,) = validate(f'actions:\n  {text}\n').warnings

    assert f"'{name}'" in warning
    assert 'loop' in warning


def test_a_name_that_is_only_a_template_may_define_anything(validate):
    """Nothing is known about the name, so a use that could be a typo is a warning, not an error."""
    (warning,) = validate("""
variables:
  key: {type: string, value: greeting}
actions:
  - save_variable: {name: "{{key}}", value: hello}
  - command: {command: "echo {{greeting}}"}
""").warnings

    assert "'greeting'" in warning


def test_parsing_logs_the_loop_warning(validate, caplog):
    with caplog.at_level(logging.WARNING):
        validate('actions:\n  - loop: {times: 2, actions: [{command: {command: "echo {{typo}}"}}]}\n')

    assert "'typo'" in caplog.text


def test_a_filter_on_a_timestamp_saved_in_a_loop_is_checked(tmp_path):
    path = tmp_path / 'playbook.yml'
    path.write_text(
        """
actions:
  - loop: {times: 1, actions: [{save_timestamp: {variable: stamp}}]}
  - command: {command: "echo {{stamp | win_path}}"}
""",
        encoding='utf-8',
    )

    with pytest.raises(ValueError, match="'win_path' cannot be used on TIMESTAMP"):
        parse_playbook(path)
