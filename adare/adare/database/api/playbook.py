"""API for playbook database operations."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cattrs
import yaml
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

from adare.database.api.base import ProjectDatabaseApi
from adare.database.models.project_models import ActionExecution, Experiment, Playbook, PlaybookItem
from adare.types.playbook import ActionType, parse_playbook, parse_playbook_text
from adare.types.playbook import Playbook as PlaybookType

log = logging.getLogger(__name__)

# Strings longer than this are not stored in ActionExecution.result_data. Screenshots
# arrive as base64 PNGs (~170 KB each); stored inline they grew a project database to
# 47 GB. Explicit screenshots are saved as files and referenced by 'screenshot_path'.
MAX_RESULT_STRING = 16 * 1024


def is_image_payload(container: dict, key: Any, item: Any) -> bool:
    """True for the ``data`` of ``{'data': <base64>, 'format': 'png'}``, how images travel over the websocket."""
    return key == 'data' and isinstance(item, str) and 'format' in container


def omitted_image_marker(data: str, image_format: Any) -> str:
    """The text an image's base64 ``data`` is replaced with in a stored action result."""
    return f'<omitted: {len(data)} chars of {image_format} data>'


def strip_bulky_values(value: Any) -> Any:
    """Copy of an action result with base64 images and oversized strings replaced by a marker."""
    if isinstance(value, dict):
        stripped = {}
        for key, item in value.items():
            if is_image_payload(value, key, item):
                stripped[key] = omitted_image_marker(item, value['format'])
            else:
                stripped[key] = strip_bulky_values(item)
        return stripped
    if isinstance(value, list | tuple):
        return [strip_bulky_values(item) for item in value]
    if isinstance(value, str) and len(value) > MAX_RESULT_STRING:
        return f'<omitted: {len(value)} chars>'
    return value


def _posix_time(value: datetime) -> float:
    """POSIX time of a stored DateTime; naive values are UTC, as adare writes them."""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


class PlaybookApi(ProjectDatabaseApi):
    """API for playbook database operations."""

    def __init__(self, project_path: Path):
        super().__init__(project_path)

    def populate_playbook_from_file(
        self, experiment: Experiment, playbook_file_path: Path, parsed_playbook: PlaybookType | None = None
    ) -> Playbook:
        """Parse YAML playbook file and populate database models."""
        try:
            # Read original YAML content for storage
            original_yaml_content = playbook_file_path.read_text(encoding='utf-8')

            # Extract VM OS and user from experiment's environment for automatic variables
            vm_os = None
            vm_user = None
            if experiment.environments:
                # Use first environment's OS info - query from global database
                env_id = experiment.environments[0].id
                from sqlalchemy.orm import joinedload

                from adare.database.api.base import GlobalDatabaseApi
                from adare.database.models.global_models import Environment, Vm

                with GlobalDatabaseApi() as global_api:
                    env = (
                        global_api._session.query(Environment)
                        .options(joinedload(Environment.vm).joinedload(Vm.osinfo))
                        .filter(Environment.id == env_id)
                        .first()
                    )
                    if env and env.vm and env.vm.osinfo:
                        vm_os = env.vm.osinfo.platform  # 'windows' or 'linux'
                        # Get VM user from config - import here to avoid circular imports
                        from adare.config import get_vm_credentials

                        if vm_os:
                            vm_user, _ = get_vm_credentials(vm_os)

            # Use pre-parsed playbook if available, otherwise parse from file
            config = parsed_playbook if parsed_playbook is not None else parse_playbook(playbook_file_path)

            # Create or update playbook record
            playbook = self._get_or_create_playbook(experiment, config, original_yaml_content)

            # Flush to get the playbook ID assigned before creating items
            self._session.flush()

            # Retire the previous version's items (for updates). A run in progress still
            # executes the items it mapped at its start, so then none may be deleted.
            self._retire_playbook_items(playbook, supersede_all=self.has_active_run(str(experiment.id)))

            # Convert actions to database items
            for order, action in enumerate(config.actions):
                self._create_playbook_item(playbook, action, order)

            self._session.commit()
            log.info(f"Populated playbook for experiment {experiment.name} with {len(config.actions)} actions")
            return playbook

        except OSError as e:
            self._session.rollback()
            log.error(f"Failed to read playbook file {playbook_file_path}: {e}", exc_info=True)
            raise
        except yaml.YAMLError as e:
            self._session.rollback()
            log.error(f"Failed to parse YAML from {playbook_file_path}: {e}", exc_info=True)
            raise
        except (ValueError, cattrs.BaseValidationError) as e:
            self._session.rollback()
            log.error(f"Failed to structure playbook data from {playbook_file_path}: {e}", exc_info=True)
            raise
        except SQLAlchemyError as e:
            self._session.rollback()
            log.error(f"Database error populating playbook from {playbook_file_path}: {e}", exc_info=True)
            raise

    def _get_or_create_playbook(
        self, experiment: Experiment, config: PlaybookType, original_yaml_content: str
    ) -> Playbook:
        """Get existing playbook or create new one."""
        playbook = self._session.query(Playbook).filter(Playbook.experiment_id == experiment.id).first()

        if playbook:
            # Update existing
            playbook.settings = self._config_to_settings_json(config)
            playbook.original_yaml_content = original_yaml_content
            playbook.version += 1
        else:
            # Create new
            playbook = Playbook(
                experiment_id=experiment.id,
                name=f"{experiment.name} Playbook",
                settings=self._config_to_settings_json(config),
                original_yaml_content=original_yaml_content,
            )
            self._session.add(playbook)

        return playbook

    def _retire_playbook_items(self, playbook: Playbook, supersede_all: bool = False) -> None:
        """Take a playbook's items out of the current playbook before new ones are added.

        Items an ``action_execution`` references are kept and marked superseded, so
        earlier runs keep their audit trail (foreign keys are off in SQLite, nothing
        else would stop the delete). Every other item is deleted -- also a superseded
        one whose runs have been deleted since. Set-based: no per-row Python.

        With ``supersede_all`` (a run of the experiment is in progress, see
        :meth:`has_active_run`) nothing is deleted: every current item is marked
        superseded, because that run mapped the items at its start and writes
        executions for the ones it has not reached yet. A later re-ingest without an
        active run deletes the superseded items no execution ended up referencing.
        """
        executed = select(ActionExecution.id).where(ActionExecution.playbook_item_id == PlaybookItem.id).exists()
        to_supersede = [PlaybookItem.playbook_id == playbook.id, PlaybookItem.superseded.is_(False)]
        if not supersede_all:
            to_supersede.append(executed)
        # 'fetch' keeps item objects already in the session in step with the rows.
        self._session.execute(
            update(PlaybookItem)
            .where(*to_supersede)
            .values(superseded=True)
            .execution_options(synchronize_session='fetch')
        )
        if not supersede_all:
            self._session.execute(
                delete(PlaybookItem)
                .where(PlaybookItem.playbook_id == playbook.id, ~executed)
                .execution_options(synchronize_session='fetch')
            )
        self._session.expire(playbook, ['items'])

    def has_active_run(self, experiment_id: str) -> bool:
        """True when a run of the experiment may still be executing its playbook.

        Decided like ``adare db compact`` does (:mod:`adare.database.maintenance`): the
        run's status is not terminal (``NON_TERMINAL_RUN_STATUSES``) and it showed
        activity -- its start/creation time or a change in its run folder -- within
        ``ACTIVITY_WINDOW_SECONDS``. An unfinished run without recent activity is stale
        (a crashed process) and does not count.
        """
        from adare.backend.experiment.run_folders import last_activity, map_db_run_path
        from adare.database.maintenance import ACTIVITY_WINDOW_SECONDS, NON_TERMINAL_RUN_STATUSES
        from adare.database.models.project_models import ExperimentRun
        from adarelib.constants import StatusEnum

        statuses = [StatusEnum[name] for name in NON_TERMINAL_RUN_STATUSES]
        cutoff = datetime.now(UTC).timestamp() - ACTIVITY_WINDOW_SECONDS
        rows = self._session.execute(
            select(ExperimentRun.path, ExperimentRun.start_time, ExperimentRun.created_at).where(
                ExperimentRun.experiment_id == experiment_id, ExperimentRun.status.in_(statuses)
            )
        ).all()
        for path, start_time, created_at in rows:
            times = [_posix_time(value) for value in (start_time, created_at) if value is not None]
            run_dir = map_db_run_path(self.project_path, path) if path else None
            if run_dir is not None and run_dir.is_dir():
                times.append(last_activity(run_dir))
            if max(times, default=0.0) >= cutoff:
                return True
        return False

    def _create_playbook_item(self, playbook: Playbook, action: ActionType, sequence_order: int) -> PlaybookItem:
        """Convert action to PlaybookItem."""
        # Determine action type from class name
        action_type = action.__class__.__name__.replace('Action', '').lower()

        # Extract target information
        target_json = None
        if hasattr(action, 'target'):
            target_json = self._target_to_json(action.target)

        # Extract parameters (all other fields)
        parameters = self._action_to_parameters_json(action)

        # Extract conditions
        conditions_json = None
        if hasattr(action, 'when') and action.when:
            conditions_json = {"when": [self._condition_to_json(cond) for cond in action.when]}

        item = PlaybookItem(
            playbook_id=playbook.id,
            item_type='action',
            sequence_order=sequence_order,
            action_type=action_type,
            target=target_json,
            parameters=parameters,
            conditions=conditions_json,
            description=getattr(action, 'description', ''),
            is_enabled=True,
        )

        self._session.add(item)
        return item

    def _config_to_settings_json(self, config: PlaybookType) -> dict[str, Any]:
        """Convert Config.settings to JSON."""
        if not config.settings:
            return {}

        result = {"idle": config.settings.idle}

        # Add optional settings if they exist
        if hasattr(config.settings, 'timeout') and config.settings.timeout is not None:
            result["timeout"] = config.settings.timeout
        if hasattr(config.settings, 'screenshot') and config.settings.screenshot is not None:
            result["screenshot"] = config.settings.screenshot
        if hasattr(config.settings, 'continue_on_test_failure'):
            result["continue_on_test_failure"] = config.settings.continue_on_test_failure
        if getattr(config.settings, 'resolution', None) is not None:
            result["resolution"] = config.settings.resolution
        if getattr(config.settings, 'effect_check', None) is not None:
            result["effect_check"] = config.settings.effect_check

        return result

    def _target_to_json(self, target) -> dict[str, Any]:
        """Convert Target object to JSON."""
        import attrs

        result = {}
        if target.image:
            result["image"] = target.image
        if target.text:
            result["text"] = target.text
        if target.icon:
            result["icon"] = target.icon
        if target.cell:
            result["cell"] = attrs.asdict(target.cell)
        if target.text_match:
            result["text_match"] = attrs.asdict(target.text_match)
        if target.position:
            result["position"] = target.position
        if target.strategy:
            result["strategy"] = self._strategy_to_json(target.strategy)
        if target.offset:
            result["offset"] = attrs.asdict(target.offset)
        if target.use_cache is not None:
            result["use_cache"] = target.use_cache
        if target.min_margin is not None:
            result["min_margin"] = target.min_margin
        return result

    def _strategy_to_json(self, strategy) -> dict[str, Any]:
        """Convert strategy object to JSON."""
        import attrs

        from adare.types.playbook import SweepStrategy

        strategy_class = strategy.__class__.__name__

        if isinstance(strategy, SweepStrategy):
            return {strategy_class: {"index": strategy.index}}
        if attrs.has(strategy):
            # For attrs-defined strategies, use attrs.asdict()
            return {strategy_class: attrs.asdict(strategy)}
        if hasattr(strategy, '__dict__'):
            # For regular classes with attributes, serialize all fields
            return {strategy_class: strategy.__dict__}
        # For simple strategies with no attributes
        return {strategy_class: {}}

    def _condition_to_json(self, condition) -> dict[str, Any]:
        """Convert condition object to JSON."""
        condition_type = condition.__class__.__name__.replace('Condition', '').lower()
        result = {"type": condition_type}

        # Serialize all non-callable attributes
        for attr_name in dir(condition):
            if not attr_name.startswith('_') and attr_name != '__class__' and hasattr(condition, attr_name):
                attr_value = getattr(condition, attr_name)
                if not callable(attr_value) and attr_value is not None:
                    result[attr_name] = self._serialize_value(attr_value)

        return result

    def _action_to_parameters_json(self, action: ActionType) -> dict[str, Any]:
        """Extract action-specific parameters to JSON."""
        parameters = {}

        # Get all attributes except common ones
        exclude_attrs = {'target', 'when', 'description'}

        for attr_name in dir(action):
            if not attr_name.startswith('_') and attr_name not in exclude_attrs and hasattr(action, attr_name):
                value = getattr(action, attr_name)
                if not callable(value):
                    parameters[attr_name] = self._serialize_value(value)

        return parameters

    def _serialize_wait_condition(self, condition) -> dict[str, Any]:
        """Serialize WaitCondition to JSON, only including the active field."""

        # Serialize only the non-None field (one must be set per WaitCondition validation)
        if condition.exists is not None:
            return {"exists": self._target_to_json(condition.exists)}
        if condition.not_exists is not None:
            return {"not_exists": self._target_to_json(condition.not_exists)}
        for name in ('file_exists', 'process_running'):
            if getattr(condition, name) is not None:
                return {name: getattr(condition, name)}
        if condition.all is not None:
            return {"all": [self._serialize_wait_condition(c) for c in condition.all]}
        if condition.any is not None:
            return {"any": [self._serialize_wait_condition(c) for c in condition.any]}
        if condition.negate is not None:
            return {"negate": self._serialize_wait_condition(condition.negate)}
        raise ValueError("Invalid WaitCondition: no active field found")

    def _serialize_value(self, value) -> Any:
        """Recursively serialize complex objects to JSON-compatible format."""
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, list):
            return [self._serialize_value(item) for item in value]
        if isinstance(value, dict):
            return {k: self._serialize_value(v) for k, v in value.items()}

        # CRITICAL: Check WaitCondition BEFORE hasattr(__dict__) because attrs classes
        # may not have __dict__ (they use __slots__ by default)
        from adare.types.playbook import ClickVerify, Target, WaitCondition

        if isinstance(value, WaitCondition):
            return self._serialize_wait_condition(value)
        # Target is a slots-based attrs class (no __dict__), so it would fall
        # through to the str() fallback below and break _json_to_target on load
        # (e.g. a DragAction's src/dst). Serialize it symmetrically here.
        if isinstance(value, Target):
            return self._target_to_json(value)
        if isinstance(value, ClickVerify):
            return {
                name: self._target_to_json(getattr(value, name))
                for name in ('exists', 'not_exists')
                if getattr(value, name) is not None
            }

        # Now check for __dict__ for other object types
        if hasattr(value, '__dict__'):
            # Check if this is an attrs class
            import attrs

            if attrs.has(value):
                # Use attrs.asdict() for attrs-defined classes
                return attrs.asdict(value, recurse=True, filter=lambda attr, val: val is not None)
            # Handle regular classes with __dict__
            result = {}
            for attr_name in dir(value):
                if not attr_name.startswith('_') and hasattr(value, attr_name):
                    attr_value = getattr(value, attr_name)
                    if not callable(attr_value):
                        result[attr_name] = self._serialize_value(attr_value)
            return result
        # Fallback: try to convert to string
        return str(value)

    def get_playbook_by_experiment(self, experiment_id: str) -> Playbook | None:
        """Get playbook for an experiment."""
        return self._session.query(Playbook).filter(Playbook.experiment_id == experiment_id).first()

    def get_playbook_items(self, playbook_id: str, parent_id: str | None = None) -> list[PlaybookItem]:
        """Get the current playbook's items, optionally filtered by parent.

        Superseded items (an earlier version's, kept for the runs that executed them)
        are left out.
        """
        query = self._session.query(PlaybookItem).filter(
            PlaybookItem.playbook_id == playbook_id, PlaybookItem.superseded.is_(False)
        )

        if parent_id:
            query = query.filter(PlaybookItem.parent_id == parent_id)
        else:
            query = query.filter(PlaybookItem.parent_id.is_(None))

        return query.order_by(PlaybookItem.sequence_order).all()

    def get_playbook_by_experiment_id(self, experiment_id: str) -> Playbook | None:
        """Get playbook by experiment ID."""
        return self._session.query(Playbook).filter(Playbook.experiment_id == experiment_id).first()

    def create_action_execution(
        self, playbook_item_id: str, experiment_run_id: str, status: str = 'pending'
    ) -> ActionExecution:
        """Create a new action execution record."""
        execution = ActionExecution(
            playbook_item_id=playbook_item_id,
            experiment_run_id=experiment_run_id,
            status=status,
            created_at=datetime.now(UTC),
        )
        self._session.add(execution)
        self._session.flush()  # Get ID assigned
        return execution

    def update_action_execution_start(self, execution_id: str) -> None:
        """Mark action execution as started."""
        execution = self._session.query(ActionExecution).filter(ActionExecution.id == execution_id).first()
        if execution:
            execution.status = 'running'
            execution.started_at = datetime.now(UTC)
            self._session.flush()

    def update_action_execution_complete(
        self,
        execution_id: str,
        success: bool,
        result_data: dict | None = None,
        error_message: str | None = None,
        attempt_number: int = 1,
    ) -> None:
        """Mark action execution as completed."""
        execution = self._session.query(ActionExecution).filter(ActionExecution.id == execution_id).first()
        if execution:
            execution.status = 'success' if success else 'failed'
            execution.completed_at = datetime.now(UTC)
            execution.result_data = strip_bulky_values(result_data)
            execution.error_message = error_message
            execution.attempt_number = attempt_number
            self._session.flush()

    def get_action_executions_by_run(self, experiment_run_id: str) -> list[ActionExecution]:
        """Get all action executions for an experiment run."""
        return (
            self._session.query(ActionExecution)
            .filter(ActionExecution.experiment_run_id == experiment_run_id)
            .order_by(ActionExecution.created_at)
            .all()
        )

    def recover_playbook_yaml(self, experiment_id: str) -> str:
        """Recover the original playbook YAML from database.

        Args:
            experiment_id: The experiment ID to recover the playbook for

        Returns:
            Original YAML content as string

        Raises:
            ValueError: If no playbook found for experiment
        """
        playbook = self.get_playbook_by_experiment_id(experiment_id)
        if not playbook:
            raise ValueError(f"No playbook found for experiment {experiment_id}")

        if not playbook.original_yaml_content:
            raise ValueError(f"No original YAML content stored for experiment {experiment_id} (legacy data)")

        return playbook.original_yaml_content

    def load_playbook_from_database(self, experiment_id: str) -> PlaybookType:
        """The playbook as it was loaded, parsed from its stored YAML text.

        The text is the only complete copy: the stored items keep what is shown and referenced,
        not every field an action or the settings can have.

        Raises:
            ValueError: If the experiment has no playbook, or one without its text (legacy data)
        """
        return parse_playbook_text(self.recover_playbook_yaml(experiment_id))
