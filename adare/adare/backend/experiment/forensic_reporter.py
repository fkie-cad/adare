"""
Forensic Report Generator for ADARE Experiments

This module generates forensic logs from completed experiment runs by querying
the database for all ActionEvent and TestEvent records. The forensic logs
provide a complete audit trail of GUI automation steps in YAML format.
"""

import json
import logging
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from adare.database.api.experiment import ExperimentApi
from adare.database.models.project_models import ActionEvent, Event, ExperimentRun, TestEvent
from adarelib.constants import StatusEnum

log = logging.getLogger(__name__)


class ForensicReporter:
    """
    Generates forensic audit logs from experiment run database records.
    """

    def generate_forensic_report(self, experiment_run_id: str, output_path: Path, project_path: Path) -> bool:
        """
        Generate forensic log for an experiment run and save to file.

        Args:
            experiment_run_id: ULID of the experiment run
            output_path: Path to save the forensic log YAML file
            project_path: Path to the project directory for database context

        Returns:
            True if report generated successfully, False otherwise
        """
        try:
            # Use ExperimentApi for database access
            with ExperimentApi(project_path) as api:
                # Query experiment run with relationships
                experiment_run = api._session.query(ExperimentRun).filter(ExperimentRun.id == experiment_run_id).first()

                if not experiment_run:
                    log.error(f"Experiment run {experiment_run_id} not found")
                    return False

                # Generate forensic data
                forensic_data = self._build_forensic_data(api._session, experiment_run)

            # Create output directory if it doesn't exist
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Write YAML file
            with open(output_path, 'w') as f:
                yaml.dump(forensic_data, f, default_flow_style=False, sort_keys=False)

            log.info(f"Forensic report generated: {output_path}")
            return True

        except (OSError, ValueError, yaml.YAMLError) as e:
            log.error(f"Failed to generate forensic report for run {experiment_run_id}: {e}")
            return False

    def _build_forensic_data(self, session: Session, experiment_run: ExperimentRun) -> dict[str, Any]:
        """Build the forensic data structure from database records."""

        # Query all events for this run, ordered by timestamp
        events = (
            session.query(Event).filter(Event.experiment_run_id == experiment_run.id).order_by(Event.timestamp).all()
        )

        # Build experiment metadata
        experiment_info = {
            'experiment_id': experiment_run.experiment.id if experiment_run.experiment else None,
            'experiment_run_id': experiment_run.id,
            'experiment_name': experiment_run.experiment.name if experiment_run.experiment else 'unknown',
            'environment_name': experiment_run.environment.name if experiment_run.environment else 'unknown',
            'environment_id': experiment_run.environment_id,
            'vm_sha256': experiment_run.vm_hash,
            'start_time': experiment_run.start_time.isoformat() + 'Z' if experiment_run.start_time else None,
            'end_time': experiment_run.end_time.isoformat() + 'Z' if experiment_run.end_time else None,
        }

        # Process events into forensic actions
        actions = []
        sequence = 1

        for event in events:
            action_entry = self._process_event_to_action(event, sequence)
            if action_entry:
                actions.append(action_entry)
                sequence += 1

        return {'forensic_log_version': '1.1', 'experiment_info': experiment_info, 'actions': actions}

    def _process_event_to_action(self, event: Event, sequence: int) -> dict[str, Any] | None:
        """Convert a database event record to forensic action entry."""

        try:
            # Extract basic event information
            action_entry = {
                'sequence': sequence,
                'timestamp': event.timestamp.isoformat() + 'Z' if event.timestamp else None,
                'action_type': self._determine_action_type(event),
                'action_description': getattr(event, 'event_type_specific', '') or 'action',
                'result': self._result(event),
            }
            if description := self._action_data(event).get('action_description'):
                action_entry['description'] = description

            # Add result details
            result_details = self._extract_result_details(event)
            if result_details:
                action_entry['result_details'] = result_details

            # Add target information for applicable action types
            target_info = self._extract_target_info(event)
            if target_info:
                action_entry['target'] = target_info

            # Add screenshot reference if available in database
            screenshot_path = self._extract_screenshot_path_from_database(event)
            if screenshot_path:
                if 'result_details' not in action_entry:
                    action_entry['result_details'] = {}
                action_entry['result_details']['screenshot'] = screenshot_path

            return action_entry

        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
            log.warning(f"Failed to process event {event.id}: {e}")
            return None

    def _determine_action_type(self, event: Event) -> str:
        """Determine the action type from event data."""
        if isinstance(event, TestEvent):
            return 'test'
        if isinstance(event, ActionEvent):
            return event.action_type or 'action'
        return event.event_type or 'event'

    @staticmethod
    def _action_data(event: Event) -> dict[str, Any]:
        data = getattr(event, 'action_data', None)
        try:
            data = json.loads(data) if isinstance(data, str) else data
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _is_start(event: Event) -> bool:
        return event.success is None and str(getattr(event, 'event_type_specific', '') or '').endswith('_start')

    def _result(self, event: Event) -> str:
        if self._is_start(event):
            return 'started'
        return 'success' if event.success else 'failed' if event.success is not None else 'unknown'

    def _extract_result_details(self, event: Event) -> dict[str, Any]:
        """Extract result details from event."""
        result_details: dict[str, Any] = {}

        # Add execution time if available
        if hasattr(event, 'execution_time') and event.execution_time is not None:
            result_details['execution_time_ms'] = round(event.execution_time * 1000)  # stored in seconds

        # Add error message if present
        if hasattr(event, 'error') and event.error:
            result_details['error'] = event.error

        # Process ActionEvent specific data
        if isinstance(event, ActionEvent) and hasattr(event, 'action_data') and event.action_data:
            try:
                action_data = json.loads(event.action_data) if isinstance(event.action_data, str) else event.action_data

                # Extract coordinates
                if 'coordinates' in action_data:
                    result_details['coordinates'] = action_data['coordinates']

                # Extract command output
                if 'output' in action_data:
                    result_details['output'] = action_data['output']

                # Extract return code for commands
                if 'return_code' in action_data:
                    result_details['return_code'] = action_data['return_code']

                # Extract text for keyboard actions (complete events store the typed text as 'text')
                if action_data.get('text_entered'):
                    result_details['text_entered'] = action_data['text_entered']
                elif action_data.get('text'):
                    result_details['text_entered'] = action_data['text']
                elif action_data.get('keys_sent'):
                    result_details['keys_sent'] = action_data['keys_sent']

                # How the action went: its error, a when: skip, the verify: outcome and the
                # automatic effect check (what makes an absence test's result credible)
                if action_data.get('error_message') and 'error' not in result_details:
                    result_details['error'] = action_data['error_message']
                if action_data.get('skipped'):
                    result_details['skipped'] = True
                for key in ('matched_text', 'verified', 'click_attempts', 'effect', 'effect_info', 'match', 'picture'):
                    if action_data.get(key) is not None:
                        result_details[key] = action_data[key]

            except (json.JSONDecodeError, TypeError) as e:
                log.debug(f"Could not parse action_data for event {event.id}: {e}")

        # Process TestEvent specific data
        if isinstance(event, TestEvent):
            if hasattr(event, 'result') and event.result:
                result_details['status'] = (
                    self._get_status_name(event.result.status_id) if hasattr(event.result, 'status_id') else 'unknown'
                )
                if hasattr(event.result, 'details') and event.result.details:
                    result_details['details'] = event.result.details

            if hasattr(event, 'abstract_test') and event.abstract_test:
                result_details['test_name'] = event.abstract_test.name

                # Extract testfunction information
                if hasattr(event.abstract_test, 'testfunction') and event.abstract_test.testfunction:
                    result_details['testfunction'] = event.abstract_test.testfunction.dotnotation

                # Executed testfunction file + version stamped at run time, plus a
                # drift flag vs the version the experiment was created against.
                if getattr(event, 'testfunction_file_name', None):
                    result_details['testfunction_file'] = event.testfunction_file_name
                    result_details['testfunction_file_version'] = event.testfunction_file_version
                    if event.testfunction_version is not None:
                        result_details['testfunction_version'] = event.testfunction_version
                    pinned_fv = getattr(event.abstract_test, 'testfunction_file_version', None)
                    if pinned_fv is not None:
                        result_details['testfunction_drift'] = (
                            pinned_fv != event.testfunction_file_version
                            or event.abstract_test.testfunction_file_sha256 != event.testfunction_file_sha256
                            or event.abstract_test.testfunction_version != event.testfunction_version
                        )

                # Extract test parameters
                if hasattr(event.abstract_test, 'parameters') and event.abstract_test.parameters:
                    parameters = {}
                    for param_entry in event.abstract_test.parameters:
                        if hasattr(param_entry, 'parameter') and hasattr(param_entry, 'value'):
                            parameters[param_entry.parameter.name] = param_entry.value
                    if parameters:
                        result_details['parameters'] = parameters

        # Add generic message
        if not result_details.get('error'):
            if self._is_start(event):
                result_details['message'] = f"{self._determine_action_type(event).title()} started"
            elif event.success:
                result_details['message'] = f"{self._determine_action_type(event).title()} executed successfully"
            elif event.success is False:
                result_details['message'] = f"{self._determine_action_type(event).title()} execution failed"
            else:
                result_details['message'] = f"{self._determine_action_type(event).title()} execution completed"

        return result_details

    def _extract_target_info(self, event: Event) -> dict[str, Any] | None:
        """Extract target information from event as YAML structure."""
        if isinstance(event, ActionEvent) and hasattr(event, 'action_data') and event.action_data:
            try:
                action_data = json.loads(event.action_data) if isinstance(event.action_data, str) else event.action_data

                # Extract target information
                if 'target_info' in action_data:
                    target_info = action_data['target_info']
                    if isinstance(target_info, dict):
                        target = {}
                        for key in ('image', 'icon', 'text', 'cell', 'position'):
                            if key in target_info:
                                target[key] = target_info[key]
                                break
                        for key in ('strategy', 'strategy_params'):
                            if key in target_info:
                                target[key] = target_info[key]
                        return target

                # Extract command for command actions - return as command target
                if 'command' in action_data:
                    return {'command': action_data['command']}

            except (json.JSONDecodeError, TypeError):
                pass

        # For test events, use test name
        if isinstance(event, TestEvent) and hasattr(event, 'abstract_test') and event.abstract_test:
            return {'test_name': event.abstract_test.name}

        return None

    def _extract_screenshot_path_from_database(self, event: Event) -> str | None:
        """Extract screenshot file path from database action data."""
        if isinstance(event, ActionEvent) and hasattr(event, 'action_data') and event.action_data:
            try:
                action_data = json.loads(event.action_data) if isinstance(event.action_data, str) else event.action_data

                # Extract screenshot path from action data
                if 'screenshot_path' in action_data:
                    return action_data['screenshot_path']

            except (json.JSONDecodeError, TypeError):
                pass

        return None

    def _get_status_name(self, status_id: str) -> str:
        """Convert status ID to readable status name."""
        try:
            status_enum = StatusEnum(int(status_id))
            if status_enum == StatusEnum.SUCCESS:
                return 'PASSED'
            if status_enum == StatusEnum.FAILED:
                return 'FAILED'
            if status_enum == StatusEnum.ERROR:
                return 'ERROR'
            if status_enum == StatusEnum.WARNING:
                return 'WARNING'
            if status_enum == StatusEnum.INCONCLUSIVE:
                return 'INCONCLUSIVE'
            return 'UNKNOWN'
        except (ValueError, TypeError):
            return 'UNKNOWN'


def generate_forensic_report_for_run(experiment_run_id: str, forensic_log_path: Path, project_path: Path) -> bool:
    """
    Convenience function to generate forensic report for an experiment run.

    Args:
        experiment_run_id: ULID of the experiment run
        forensic_log_path: Path to save the forensic log file
        project_path: Path to the project directory for database context

    Returns:
        True if report generated successfully, False otherwise
    """
    reporter = ForensicReporter()
    return reporter.generate_forensic_report(experiment_run_id, forensic_log_path, project_path)
