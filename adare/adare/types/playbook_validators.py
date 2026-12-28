"""
Playbook Validation Module

Provides extensible validation framework for playbooks loaded from YAML files.
Validates variable usage, definitions, and other playbook constraints before
serialization to database.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field

import attrs

from adare.types.playbook import (
    BACKGROUND_CAPTURE,
    ActionTestAction,
    ActionType,
    BlockAction,
    CommandAction,
    ContinueAction,
    DragAction,
    KeyboardAction,
    LoopAction,
    Playbook,
    PullAction,
    SaveTimestampAction,
    SaveVariableAction,
    StopAction,
    Target,
    WaitUntilAction,
)

log = logging.getLogger(__name__)


@dataclass
class ValidationError:
    """Represents a validation error with context."""

    message: str
    action_index: int | None = None
    action_type: str | None = None
    field_name: str | None = None
    variable_name: str | None = None

    def __str__(self) -> str:
        parts = [f"Validation Error: {self.message}"]
        if self.action_index is not None:
            parts.append(f"at action index {self.action_index}")
        if self.action_type:
            parts.append(f"({self.action_type})")
        if self.field_name:
            parts.append(f"in field '{self.field_name}'")
        return " ".join(parts)


@dataclass
class ValidationResult:
    """Result of playbook validation."""

    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        """Check if validation passed (no errors)."""
        return len(self.errors) == 0

    def add_error(
        self,
        message: str,
        action_index: int | None = None,
        action_type: str | None = None,
        field_name: str | None = None,
        variable_name: str | None = None,
    ):
        """Add a validation error."""
        self.errors.append(
            ValidationError(
                message=message,
                action_index=action_index,
                action_type=action_type,
                field_name=field_name,
                variable_name=variable_name,
            )
        )

    def add_warning(self, message: str):
        """Add a validation warning."""
        self.warnings.append(message)

    def merge(self, other: ValidationResult):
        """Merge another validation result into this one."""
        self.errors.extend(other.errors)
        self.warnings.extend(other.warnings)


#: Types of the variables that are always available (adarelib.common.automatic_variables).
AUTOMATIC_VARIABLE_TYPES = {
    'adare_user_home': 'PATH',
    'adare_username': 'STRING',
    'adare_user_documents': 'PATH',
    'adare_user_desktop': 'PATH',
    'adare_user_downloads': 'PATH',
    'adare_os': 'STRING',
    'adare_temp_dir': 'PATH',
    'adare_system_drive': 'PATH',  # Windows only
    'adare_root_dir': 'PATH',  # Linux only
    'adare_shared': 'PATH',
    'adare_shared_tools': 'PATH',
    'adare_shared_data': 'PATH',
    'adare_project_shared': 'PATH',
    'adare_project_shared_tools': 'PATH',
    'adare_project_shared_data': 'PATH',
    'adare_run_dir': 'PATH',
}

TEMPLATE_PATTERN = re.compile(r'\{\{.*?\}\}')

#: Part of a reference's action type that says it is inside a loop, e.g. ``LoopAction.loop[0]``.
LOOP_MARKER = '.loop'


def _in_loop(action_type: str) -> bool:
    return LOOP_MARKER in action_type


def iter_actions(actions: list[ActionType]) -> Iterator[ActionType]:
    """Every action, depth first, including those nested in blocks and loops."""
    for action in actions:
        yield action
        if isinstance(action, (BlockAction, LoopAction)):
            yield from iter_actions(action.actions)


def defined_variable(action: ActionType) -> str | None:
    """The variable name an action saves under, as written (it may contain a template)."""
    if isinstance(action, SaveTimestampAction):
        return action.variable
    if isinstance(action, SaveVariableAction):
        return action.name
    if isinstance(action, CommandAction) and action.capture:
        return action.capture.variable
    return None


def literal_name(name: str | None) -> str | None:
    """``name`` unless it is empty or contains a template, which only the run can resolve."""
    return name if name and not TEMPLATE_PATTERN.search(name) else None


class PlaybookValidator(ABC):
    """Base class for playbook validators."""

    @abstractmethod
    def validate(self, playbook: Playbook) -> ValidationResult:
        """
        Validate the playbook and return results.

        Args:
            playbook: Playbook to validate

        Returns:
            ValidationResult with errors and warnings
        """
        pass


class SettingsValidator(PlaybookValidator):
    """Validates playbook-level `Settings` fields."""

    _RESOLUTION_RE = re.compile(r'^\d+x\d+$')

    def validate(self, playbook: Playbook) -> ValidationResult:
        result = ValidationResult()
        settings = getattr(playbook, 'settings', None)
        if settings is None:
            return result

        resolution = getattr(settings, 'resolution', None)
        if resolution is not None and not self._RESOLUTION_RE.match(str(resolution)):
            result.add_error(
                f"settings.resolution must be in 'WxH' format (e.g. '1280x1024'), got '{resolution}'",
                field_name='settings.resolution',
            )
        return result


class ArchiveDstValidator(PlaybookValidator):
    """Validates the mapping form (``{archive: ..., member: ...}``) of a test's ``dst`` and ``other_dst``."""

    def validate(self, playbook: Playbook) -> ValidationResult:
        from adarelib.testset.archive import PATH_PARAMETERS, mapping_errors

        result = ValidationResult()
        for test in getattr(playbook, 'tests', None) or []:
            parameter = test.parameter if isinstance(test.parameter, dict) else {}
            for name in PATH_PARAMETERS:
                value = parameter.get(name)
                if value is not None and not isinstance(value, (str, dict)):
                    result.add_error(
                        f"test '{test.name}': {name} must be a path or a mapping with 'archive' (and 'member')",
                        field_name=f'parameter.{name}',
                    )
                for message in mapping_errors(value):
                    if name != 'dst':
                        message = message.replace('dst mapping', f'{name} mapping')
                    result.add_error(f"test '{test.name}': {message}", field_name=f'parameter.{name}')
        return result


class VariableUsageValidator(PlaybookValidator):
    """Extracts all variable references from playbook actions."""

    # Pattern to match {{variable_name}} with optional filters
    VARIABLE_PATTERN = re.compile(r'\{\{\s*(\w+)(?:\s*\|[^}]*)?\s*\}\}')

    def validate(self, playbook: Playbook) -> ValidationResult:
        """
        Extract all variable references from the playbook.

        This validator doesn't produce errors itself, but collects
        variable usage information for other validators.
        """
        result = ValidationResult()
        self.variable_references = self._extract_all_references(playbook)
        log.debug(f"Found variable references: {self.variable_references}")
        return result

    def _extract_all_references(self, playbook: Playbook) -> dict[str, list[tuple]]:
        """
        Extract all variable references from playbook.

        Returns:
            Dict mapping variable names to list of (action_index, action_type, field_name) tuples
        """
        references: dict[str, list[tuple]] = {}

        for idx, action in enumerate(playbook.actions):
            action_type = action.__class__.__name__
            action_refs = self._extract_from_action(action, idx, action_type)

            for var_name, locations in action_refs.items():
                if var_name not in references:
                    references[var_name] = []
                references[var_name].extend(locations)

        return references

    def _extract_from_action(self, action: ActionType, action_index: int, action_type: str) -> dict[str, list[tuple]]:
        """Extract variable references from a single action."""
        references: dict[str, list[tuple]] = {}

        # Check description (common to all actions)
        if hasattr(action, 'description') and action.description:
            self._extract_from_string(action.description, 'description', action_index, action_type, references)

        # Check target fields (ClickAction, GotoAction, etc.)
        if hasattr(action, 'target') and action.target:
            self._extract_from_target(action.target, 'target', action_index, action_type, references)
        until = getattr(action, 'until', None)
        if until:
            self._extract_from_target(until, 'until', action_index, action_type, references)

        # ClickAction.verify targets
        click_verify = getattr(action, 'verify', None)
        if click_verify is not None:
            for field_name in ('exists', 'not_exists'):
                verify_target = getattr(click_verify, field_name, None)
                if verify_target:
                    self._extract_from_target(
                        verify_target, f'verify.{field_name}', action_index, action_type, references
                    )

        # Dispatch to type-specific extractors
        for action_cls, extractor in self._action_extractors():
            if isinstance(action, action_cls):
                extractor(action, action_index, action_type, references)

        return references

    def _action_extractors(self):
        """Yield (action_class, extractor_callable) pairs for variable extraction."""
        yield DragAction, self._extract_from_drag
        yield KeyboardAction, self._extract_from_keyboard
        yield CommandAction, self._extract_from_command
        yield PullAction, self._extract_from_pull
        yield ActionTestAction, self._extract_from_test
        yield BlockAction, self._extract_from_block_refs
        yield LoopAction, self._extract_from_loop_refs
        yield WaitUntilAction, self._extract_from_wait_until_refs
        yield (StopAction, ContinueAction), self._extract_from_stop_continue

    def _extract_from_drag(self, action, action_index, action_type, references):
        """Extract variable references from DragAction src/dst targets."""
        if action.src:
            self._extract_from_target(action.src, 'src', action_index, action_type, references)
        if action.dst:
            self._extract_from_target(action.dst, 'dst', action_index, action_type, references)

    def _extract_from_keyboard(self, action, action_index, action_type, references):
        """Extract variable references from KeyboardAction text."""
        if action.text:
            self._extract_from_string(action.text, 'text', action_index, action_type, references)

    def _extract_from_command(self, action, action_index, action_type, references):
        """Extract variable references from CommandAction fields."""
        if action.command:
            self._extract_from_string(action.command, 'command', action_index, action_type, references)
        if action.cwd:
            self._extract_from_string(action.cwd, 'cwd', action_index, action_type, references)
        if action.env:
            for key, value in action.env.items():
                self._extract_from_string(str(value), f'env.{key}', action_index, action_type, references)

    def _extract_from_pull(self, action, action_index, action_type, references):
        """Extract variable references from PullAction paths."""
        if action.src:
            if isinstance(action.src, list):
                for src_item in action.src:
                    self._extract_from_string(src_item, 'src', action_index, action_type, references)
            else:
                self._extract_from_string(action.src, 'src', action_index, action_type, references)
        if action.dst:
            self._extract_from_string(action.dst, 'dst', action_index, action_type, references)

    def _extract_from_test(self, action, action_index, action_type, references):
        """Extract variable references from ActionTestAction name."""
        if action.name:
            self._extract_from_string(action.name, 'name', action_index, action_type, references)

    def _extract_from_block_refs(self, action, action_index, action_type, references):
        """Extract variable references from BlockAction nested actions."""
        for nested_idx, nested_action in enumerate(action.actions):
            nested_refs = self._extract_from_action(nested_action, action_index, f"{action_type}.block[{nested_idx}]")
            for var_name, locations in nested_refs.items():
                if var_name not in references:
                    references[var_name] = []
                references[var_name].extend(locations)

    def _extract_from_loop_refs(self, action, action_index, action_type, references):
        """Extract variable references from a loop's items and body, without the loop's own variables."""
        if isinstance(action.items, str):
            self._extract_from_string(action.items, 'items', action_index, f'{action_type}{LOOP_MARKER}', references)
        loop_variables = {'index', 'total'}
        if action.items is not None:
            loop_variables.add(action.item_var or 'item')
        for nested_idx, nested_action in enumerate(action.actions):
            nested_type = f'{action_type}{LOOP_MARKER}[{nested_idx}]'
            for var_name, locations in self._extract_from_action(nested_action, action_index, nested_type).items():
                if var_name not in loop_variables:
                    references.setdefault(var_name, []).extend(locations)

    def _extract_from_wait_until_refs(self, action, action_index, action_type, references):
        """Extract variable references from WaitUntilAction condition targets."""
        self._extract_from_wait_condition(action.condition, 'condition', action_index, action_type, references)

    def _extract_from_stop_continue(self, action, action_index, action_type, references):
        """Extract variable references from StopAction/ContinueAction conditions."""
        if action.condition:
            var_name = action.condition.variable
            if var_name not in references:
                references[var_name] = []
            references[var_name].append((action_index, action_type, 'condition.variable'))

    def _extract_from_target(
        self, target: Target, field_prefix: str, action_index: int, action_type: str, references: dict[str, list[tuple]]
    ):
        """Extract variables from Target object."""
        if target.text:
            self._extract_from_string(target.text, f'{field_prefix}.text', action_index, action_type, references)
        if target.image:
            self._extract_from_string(target.image, f'{field_prefix}.image', action_index, action_type, references)
        if target.icon:
            self._extract_from_string(target.icon, f'{field_prefix}.icon', action_index, action_type, references)
        if target.cell:
            for name in ('row', 'column'):
                self._extract_from_string(
                    getattr(target.cell, name), f'{field_prefix}.cell.{name}', action_index, action_type, references
                )

    def _extract_from_wait_condition(
        self, condition, field_prefix: str, action_index: int, action_type: str, references: dict[str, list[tuple]]
    ):
        """Extract variables from WaitCondition recursively."""
        if condition.exists:
            self._extract_from_target(condition.exists, f'{field_prefix}.exists', action_index, action_type, references)
        elif condition.not_exists:
            self._extract_from_target(
                condition.not_exists, f'{field_prefix}.not_exists', action_index, action_type, references
            )
        elif text := condition.file_exists or condition.process_running:
            name = 'file_exists' if condition.file_exists else 'process_running'
            self._extract_from_string(text, f'{field_prefix}.{name}', action_index, action_type, references)
        elif condition.all:
            for idx, subcond in enumerate(condition.all):
                self._extract_from_wait_condition(
                    subcond, f'{field_prefix}.all[{idx}]', action_index, action_type, references
                )
        elif condition.any:
            for idx, subcond in enumerate(condition.any):
                self._extract_from_wait_condition(
                    subcond, f'{field_prefix}.any[{idx}]', action_index, action_type, references
                )
        elif condition.negate:
            self._extract_from_wait_condition(
                condition.negate, f'{field_prefix}.negate', action_index, action_type, references
            )

    def _extract_from_string(
        self, text: str, field_name: str, action_index: int, action_type: str, references: dict[str, list[tuple]]
    ):
        """Extract variable names from string using regex pattern."""
        matches = self.VARIABLE_PATTERN.findall(text)
        for var_name in matches:
            if var_name not in references:
                references[var_name] = []
            references[var_name].append((action_index, action_type, field_name))


class FilterValidator(PlaybookValidator):
    """Validates that filters used on variables are valid for their types."""

    # Map variable types to their allowed filters
    TYPE_FILTERS = {
        'TIMESTAMP': {'timezone', 'format', 'tolerance', 'localtime'},
        'STRING': {'win_path', 'posix_path', 'double_backslash'},
        'REGEX': {'double_backslash'},
        'PATH': {'win_path', 'posix_path', 'double_backslash'},
        'INTEGER': set(),
        'FLOAT': set(),
        'BOOLEAN': set(),
        'LIST': set(),
        'DICT': set(),
    }

    # Pattern to extract filter names from filter chain: | filter_name(...) or | filter_name
    FILTER_PATTERN = re.compile(r'\|\s*(\w+)(?:\s*\([^)]*\))?')

    def __init__(self, usage_validator: VariableUsageValidator):
        """
        Initialize validator.

        Args:
            usage_validator: VariableUsageValidator to get variable references from
        """
        self.usage_validator = usage_validator

    def validate(self, playbook: Playbook) -> ValidationResult:
        """
        Validate that filters used on variables match their types.

        Checks:
        1. Filters are known/valid
        2. Filters are compatible with variable type
        """
        result = ValidationResult()

        # Get variable types from playbook
        variable_types = self._get_variable_types(playbook)
        log.debug(f"Variable types: {variable_types}")

        # Check filters for each variable reference
        for var_name, locations in self.usage_validator.variable_references.items():
            var_type = variable_types.get(var_name)
            if not var_type:
                # Variable not defined - VariableDefinitionValidator will catch this
                continue

            # Extract and validate filters for this variable
            for action_index, action_type, field_name in locations:
                if _in_loop(action_type):
                    continue
                filters = self._extract_filters_from_action(playbook, action_index, field_name, var_name)

                for filter_name in filters:
                    # Check if filter is valid for this variable type
                    allowed_filters = self.TYPE_FILTERS.get(var_type, set())

                    if filter_name not in allowed_filters:
                        # Check if filter is completely unknown
                        all_known_filters = set()
                        for filters_set in self.TYPE_FILTERS.values():
                            all_known_filters.update(filters_set)

                        if filter_name not in all_known_filters:
                            result.add_error(
                                message=f"Unknown filter '{filter_name}' used on variable '{var_name}'",
                                action_index=action_index,
                                action_type=action_type,
                                field_name=field_name,
                                variable_name=var_name,
                            )
                        else:
                            result.add_error(
                                message=f"Filter '{filter_name}' cannot be used on {var_type} variable '{var_name}'. "
                                f"Valid filters for {var_type}: {', '.join(sorted(allowed_filters)) if allowed_filters else 'none'}",
                                action_index=action_index,
                                action_type=action_type,
                                field_name=field_name,
                                variable_name=var_name,
                            )

        return result

    def _get_variable_types(self, playbook: Playbook) -> dict[str, str]:
        """
        Get mapping of variable names to their types.

        Returns:
            Dict mapping variable name to type string (e.g., 'TIMESTAMP', 'STRING')
        """
        types = {}

        # Get types from variables section
        if playbook.variables:
            for var_name, variable in playbook.variables.variables.items():
                types[var_name] = variable.type.name

        types.update(AUTOMATIC_VARIABLE_TYPES)

        for action in iter_actions(playbook.actions):
            var_name = literal_name(defined_variable(action))
            if not var_name:
                continue
            if isinstance(action, SaveTimestampAction):
                types[var_name] = 'TIMESTAMP'
            elif isinstance(action, CommandAction):
                # Captured output is auto-inferred at runtime; STRING is the default
                types[var_name] = 'STRING'

        return types

    def _extract_filters_from_action(
        self, playbook: Playbook, action_index: int, field_name: str, var_name: str
    ) -> list[str]:
        """
        Extract filter names used on a specific variable in a specific action field.

        Returns:
            List of filter names (e.g., ['format', 'tolerance'])
        """
        action = playbook.actions[action_index]

        # Get the string value for the field
        field_value = self._get_field_value(action, field_name)
        if not field_value:
            return []

        # Find variable references with this name in the field value
        # Pattern: {{var_name | filter1 | filter2(...)}}
        var_pattern = re.compile(r'\{\{\s*' + re.escape(var_name) + r'\s*(\|[^}]*)?\s*\}\}')

        filters = []
        for match in var_pattern.finditer(field_value):
            filter_chain = match.group(1)  # The | filter1 | filter2 part
            if filter_chain:
                # Extract individual filter names
                filter_matches = self.FILTER_PATTERN.findall(filter_chain)
                filters.extend(filter_matches)

        return filters

    def _get_field_value(self, action: ActionType, field_name: str) -> str | None:
        """Get string value of a field from an action."""
        # Handle nested field names like 'target.text', 'env.PATH', etc.
        parts = field_name.split('.')

        current = action
        for part in parts:
            # Handle array indexing in field names like 'block[0]'
            if '[' in part:
                # For now, skip array indexing in blocks
                # This would require more complex traversal
                return None

            if not hasattr(current, part):
                return None
            current = getattr(current, part)

        return str(current) if current is not None else None


class DuplicateVariableValidator(PlaybookValidator):
    """Validates that variable names are not duplicated."""

    def validate(self, playbook: Playbook) -> ValidationResult:
        """
        Validate that variable names are unique across all sources.

        Checks:
        1. No duplicate variable definitions in the variables section
        2. save_timestamp actions don't create variables that already exist
        3. Multiple save_timestamp actions don't use the same variable name
        """
        result = ValidationResult()

        # Track all variable definitions with their sources
        variable_sources: dict[str, list[tuple]] = {}  # var_name -> [(source, location)]

        # Check variables section (note: YAML will already merge duplicates,
        # but we can detect if someone redefines a variable)
        if playbook.variables:
            for var_name in playbook.variables.variables:
                if var_name not in variable_sources:
                    variable_sources[var_name] = []
                variable_sources[var_name].append(('variables_section', None, None))

        # Check save_timestamp actions
        self._collect_save_timestamp_variables(playbook.actions, variable_sources)

        # Find duplicates - warn but don't error (later definition wins)
        for var_name, sources in variable_sources.items():
            if len(sources) > 1:
                # Report duplicate definitions as warnings
                source_descriptions = []
                for source_type, action_idx, action_type in sources:
                    if source_type == 'variables_section':
                        source_descriptions.append("variables section")
                    elif source_type == 'save_timestamp':
                        source_descriptions.append(f"save_timestamp at action index {action_idx} ({action_type})")
                    elif source_type == 'command_capture':
                        source_descriptions.append(f"command capture at action index {action_idx} ({action_type})")

                # Check if it's an automatic variable being overridden
                if var_name in AUTOMATIC_VARIABLE_TYPES:
                    result.add_warning(
                        f"Variable '{var_name}' is defined multiple times: "
                        f"{', '.join(source_descriptions)}. "
                        f"This overrides an automatic variable. The later definition will be used."
                    )
                else:
                    result.add_warning(
                        f"Variable '{var_name}' is defined multiple times: "
                        f"{', '.join(source_descriptions)}. "
                        f"The later definition will be used."
                    )

        return result

    def _collect_save_timestamp_variables(
        self, actions: list[ActionType], variable_sources: dict[str, list[tuple]], action_offset: int = 0
    ) -> None:
        """
        Collect variable names from save_timestamp and command capture actions recursively.

        Args:
            actions: List of actions to scan
            variable_sources: Dict to populate with variable sources
            action_offset: Offset for action indices (for nested blocks)
        """
        for idx, action in enumerate(actions):
            action_index = action_offset + idx

            if isinstance(action, SaveTimestampAction):
                var_name = literal_name(action.variable)
                if var_name:
                    if var_name not in variable_sources:
                        variable_sources[var_name] = []
                    variable_sources[var_name].append(('save_timestamp', action_index, action.__class__.__name__))

            # Check command capture actions
            if isinstance(action, CommandAction) and action.capture:
                var_name = literal_name(action.capture.variable)
                if var_name:
                    if var_name not in variable_sources:
                        variable_sources[var_name] = []
                    variable_sources[var_name].append(('command_capture', action_index, action.__class__.__name__))

            # Recursively check block actions
            if isinstance(action, BlockAction):
                self._collect_save_timestamp_variables(action.actions, variable_sources, action_offset=action_index)


class VariableDefinitionValidator(PlaybookValidator):
    """Validates that all referenced variables are defined."""

    def __init__(self, usage_validator: VariableUsageValidator):
        """
        Initialize validator.

        Args:
            usage_validator: VariableUsageValidator to get variable references from
        """
        self.usage_validator = usage_validator

    def validate(self, playbook: Playbook) -> ValidationResult:
        """
        Validate that all referenced variables are defined.

        Variables can be defined in:
        1. The 'variables' section of the playbook
        2. Actions that save one at runtime (save_timestamp, save_variable, command capture)

        A name with a template in it (``var_{{index}}``) defines every name it can expand to. What
        is only a suspicion is a warning: an undefined variable inside a loop, and one that only a
        name without any fixed text (``{{key}}``) could define.
        """
        result = ValidationResult()

        # Collect defined variables
        defined_vars = self._collect_defined_variables(playbook)
        log.debug(f"Defined variables: {defined_vars}")

        name_patterns, any_name_possible = self._templated_names(playbook)

        # Check each referenced variable
        for var_name, locations in self.usage_validator.variable_references.items():
            if var_name not in defined_vars and not any(pattern.fullmatch(var_name) for pattern in name_patterns):
                # Variable is used but not defined
                for action_index, action_type, field_name in locations:
                    if _in_loop(action_type):
                        result.add_warning(
                            f"Variable '{var_name}' is used in a loop but not defined "
                            f"(action {action_index}, {action_type}, field '{field_name}')"
                        )
                        continue
                    if any_name_possible:
                        result.add_warning(
                            f"Variable '{var_name}' is used but only an action whose variable name is a template "
                            f"could define it (action {action_index}, {action_type}, field '{field_name}')"
                        )
                        continue
                    result.add_error(
                        message=f"Variable '{var_name}' is used but not defined",
                        action_index=action_index,
                        action_type=action_type,
                        field_name=field_name,
                        variable_name=var_name,
                    )

        return result

    @staticmethod
    def _templated_names(playbook: Playbook) -> tuple[list[re.Pattern[str]], bool]:
        """Patterns of the templated names actions save under, and whether one has no fixed text at all."""
        patterns = []
        any_name_possible = False
        for action in iter_actions(playbook.actions):
            name = defined_variable(action)
            if not name or literal_name(name):
                continue
            fixed = TEMPLATE_PATTERN.split(name)
            if any(fixed):
                patterns.append(re.compile('.+'.join(re.escape(part) for part in fixed)))
            else:
                any_name_possible = True
        return patterns, any_name_possible

    def _collect_defined_variables(self, playbook: Playbook) -> set[str]:
        """Names from the ``variables`` section, automatic variables, and names actions save under."""
        defined = set(AUTOMATIC_VARIABLE_TYPES)
        if playbook.variables:
            defined.update(playbook.variables.variables)
        defined.update(
            name for action in iter_actions(playbook.actions) if (name := literal_name(defined_variable(action)))
        )
        return defined


class MachineRoutingValidator(PlaybookValidator):
    """Validates that every action specifies a valid `machine:` when the playbook is multi-machine.

    Single-machine playbooks (no `machines:` section, or exactly one entry) are
    exempt -- the implicit `None` machine key covers them. This fails fast at
    parse time, before an experiment run ever boots a VM, rather than routing an
    unmarked action to the wrong machine (or crashing) mid-run.
    """

    def validate(self, playbook: Playbook) -> ValidationResult:
        result = ValidationResult()
        machines = getattr(playbook, 'machines', None)
        if not machines or len(machines) < 2:
            return result

        valid_keys = set(machines.keys())
        self._check_actions(playbook.actions, valid_keys, result)
        return result

    def _check_actions(
        self, actions: list[ActionType], valid_keys: set[str], result: ValidationResult, action_offset: int = 0
    ) -> None:
        for idx, action in enumerate(actions):
            action_index = action_offset + idx
            action_type = action.__class__.__name__
            machine = getattr(action, 'machine', None)

            if machine is None:
                result.add_error(
                    message=(
                        "Playbook defines multiple machines "
                        f"({', '.join(sorted(valid_keys))}) but this action has no "
                        "'machine:' field. Every action must specify which machine "
                        "it targets (directly, or inherited from an enclosing "
                        "block/loop)."
                    ),
                    action_index=action_index,
                    action_type=action_type,
                    field_name='machine',
                )
            elif machine not in valid_keys:
                result.add_error(
                    message=(
                        f"Action specifies machine '{machine}', which is not "
                        f"defined in the playbook's 'machines:' section "
                        f"({', '.join(sorted(valid_keys))})."
                    ),
                    action_index=action_index,
                    action_type=action_type,
                    field_name='machine',
                )

            if isinstance(action, (BlockAction, LoopAction)):
                self._check_actions(action.actions, valid_keys, result, action_offset=action_index)


class BackgroundCommandValidator(PlaybookValidator):
    """Refuses ``capture`` on a background command: there is no output to capture yet."""

    def validate(self, playbook: Playbook) -> ValidationResult:
        result = ValidationResult()
        for index, top_level in enumerate(playbook.actions):
            for action in iter_actions([top_level]):
                if isinstance(action, CommandAction) and action.background and action.capture:
                    result.add_error(BACKGROUND_CAPTURE, index, type(action).__name__, 'capture')
        return result


def validate_playbook(playbook: Playbook) -> None:
    """
    Validate playbook and raise ValueError if validation fails.

    Args:
        playbook: Playbook to validate

    Raises:
        ValueError: If validation fails with detailed error messages
    """
    # Run all validators
    usage_validator = VariableUsageValidator()
    duplicate_validator = DuplicateVariableValidator()
    definition_validator = VariableDefinitionValidator(usage_validator)
    filter_validator = FilterValidator(usage_validator)
    settings_validator = SettingsValidator()
    machine_routing_validator = MachineRoutingValidator()
    archive_dst_validator = ArchiveDstValidator()

    # The steps outside of `actions` are validated like main steps (variables, filters, machine
    # routing): validate a view where they follow the main actions. Their indices continue after
    # the main ones and are re-labelled in the messages below.
    extra = [(step, f'on_failure step {i}') for i, step in enumerate(playbook.on_failure, 1)]
    first_machine = next(iter(playbook.machines or {}), None)
    for number, rule in enumerate(playbook.popups, 1):
        steps = [WaitUntilAction(condition=rule.when), *rule.actions]
        for i, step in enumerate(steps):
            if getattr(step, 'machine', '') is None:  # it runs on the machine of the step that failed
                step = attrs.evolve(step, machine=first_machine)
            extra.append((step, f'popups rule {number}, step {i}' if i else f'popups rule {number}'))
    main_count = len(playbook.actions)
    playbook_view = playbook
    if extra:
        steps = [*playbook.actions, *(step for step, _ in extra)]
        playbook_view = attrs.evolve(playbook, actions=steps, on_failure=[], popups=[])

    validators = [
        settings_validator,
        usage_validator,
        duplicate_validator,  # Check for duplicates before checking definitions
        definition_validator,
        filter_validator,
        machine_routing_validator,
        archive_dst_validator,
        BackgroundCommandValidator(),
    ]

    # Collect all validation results
    combined_result = ValidationResult()
    for validator in validators:
        result = validator.validate(playbook_view)
        combined_result.merge(result)

    for error in combined_result.errors:
        if error.action_index is not None and error.action_index >= main_count:
            error.message = f"[{extra[error.action_index - main_count][1]}] {error.message}"
            error.action_index = None

    # Log warnings
    for warning in combined_result.warnings:
        log.warning(f"Playbook validation warning: {warning}")

    # Raise error if validation failed
    if not combined_result.is_valid:
        error_messages = [str(error) for error in combined_result.errors]
        error_summary = "\n".join(error_messages)
        raise ValueError(f"Playbook validation failed:\n{error_summary}")

    log.info(f"Playbook validation passed ({len(combined_result.warnings)} warnings)")
