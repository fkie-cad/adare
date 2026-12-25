"""
Test tool methods for AdareVMServer.

Provides testfunction upload, variable management, and test execution
capabilities for the VM guest agent.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import importlib
import json
import logging
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from adarelib.websocket.protocol import EventType

log = logging.getLogger(__name__)

_IMPORT_FAILURES = ('ModuleNotFoundError', 'ImportError')
_MISSING_MODULE = re.compile(r"No module named '([^']+)'")


def _installed_adarelib_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version('adarelib')
    except PackageNotFoundError:
        return 'unknown'


def load_failure_hints(exception_type: str, exception_message: str) -> list[str]:
    """Remediation hints for a testfunction collection that failed to import.

    Collections are uploaded fresh for every run, but adarelib is whatever wheel
    the guest was provisioned with; an import error naming adarelib means that
    wheel predates an API the collection uses, not a missing third-party package.
    """
    if exception_type not in _IMPORT_FAILURES:
        return []
    if 'adarelib' in exception_message:
        return [
            f"The guest's adarelib {_installed_adarelib_version()} lacks an API this collection uses "
            '(testfunctions are uploaded fresh, adarelib is installed with the agent)',
            'Rerun the experiment so the agent wheels are rebuilt and reinstalled, or run `adare runtime build`',
        ]
    match = _MISSING_MODULE.search(exception_message)
    if not match:
        return []
    return [
        f'Install missing dependency: uv add {match.group(1)}',
        'Or run experiment with dependency auto-installation enabled',
    ]


def not_found_messages(function_name: str, supported_tests: dict[str, Any]) -> list[str]:
    """Error lines for a test function that no loaded collection provides.

    When no collection was loaded at all, the real problem is the upload (an empty or
    missing testfunction archive), so say that instead of printing an empty "Available:".
    """
    available_functions = sorted(
        f"{coll_name}.{func_name}" for coll_name, coll_funcs in supported_tests.items() for func_name in coll_funcs
    )
    if not available_functions:
        return [
            f"Test function '{function_name}' not found",
            "No testfunctions were uploaded to the guest (no testfunction collection is loaded); "
            "the host-side upload was empty or failed - check the host log for the testfunction upload",
        ]
    shown = ', '.join(available_functions[:10])
    return [
        f"Test function '{function_name}' not found",
        f"Available: {shown}{'...' if len(available_functions) > 10 else ''}",
    ]


def _unpack_testfunctions(testfunctions_data: str) -> Path:
    """Extract an uploaded archive into a new temporary directory; nothing is left behind if that fails."""
    zip_data = base64.b64decode(testfunctions_data)
    directory = Path(tempfile.mkdtemp(prefix="adare_testfunctions_"))
    try:
        zip_path = directory / "testfunctions.zip"
        zip_path.write_bytes(zip_data)
        shutil.unpack_archive(zip_path, directory)
        zip_path.unlink()
    except OSError:  # shutil.ReadError (not an archive) included
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


class TestToolsMixin:
    """Mixin providing test management tool methods."""

    # Uploaded testfunctions, and the ones loaded from _loaded_dir. The lock makes a test wait for a
    # load in progress (the one started by the upload) instead of loading a second time.
    testfunctions_dir: Path | None = None
    _testfunction_cache: dict[str, Any] | None = None
    _loaded_dir: Path | None = None
    _load_lock = threading.Lock()

    async def _upload_testfunctions(self, websocket, testfunctions_data: str):
        """Replace the testfunctions by the uploaded ones and start loading them."""
        await self.send_event(websocket, EventType.LOG, {"message": "Uploading testfunctions"})

        try:
            new_dir = await asyncio.to_thread(_unpack_testfunctions, testfunctions_data)
            previous_dir, self.testfunctions_dir = self.testfunctions_dir, new_dir
            self._start_background_task(self._preload_testfunctions(previous_dir))

            await self.send_event(websocket, EventType.LOG, {"message": f"Testfunctions uploaded to {new_dir}"})

            return {
                "status": "success",
                "message": f"Testfunctions uploaded to {new_dir}",
                "path": str(new_dir),
            }

        except binascii.Error as e:
            log.error(f"Invalid base64 data: {e}")
            await self.send_event(websocket, EventType.ERROR, {"message": f"Invalid base64 data: {e}"})
            return {"status": "error", "message": f"Invalid base64 data: {e}"}
        except shutil.ReadError as e:
            log.error(f"Archive extraction failed: {e}")
            await self.send_event(websocket, EventType.ERROR, {"message": f"Archive extraction failed: {e}"})
            return {"status": "error", "message": f"Archive extraction failed: {e}"}
        except OSError as e:
            log.error(f"File operation failed: {e}")
            await self.send_event(websocket, EventType.ERROR, {"message": f"File operation failed: {e}"})
            return {"status": "error", "message": f"File operation failed: {e}"}
        except Exception as e:
            log.error(f"Unexpected upload error: {e}", exc_info=True)
            await self.send_event(websocket, EventType.ERROR, {"message": f"Upload failed: {e}"})
            return {"status": "error", "message": str(e)}

    async def _preload_testfunctions(self, previous_dir: Path | None) -> None:
        """Load the uploaded testfunctions now, so the first test does not spend its timeout on it."""
        if previous_dir is not None:
            await asyncio.to_thread(shutil.rmtree, previous_dir, ignore_errors=True)
        try:
            await asyncio.to_thread(self._load_testfunctions, ahead=True)
        except (ImportError, OSError) as e:
            log.warning(f"Could not load the testfunctions ahead of the first test, which will try again: {e}")

    def _load_testfunctions(self, ahead: bool = False) -> dict[str, Any]:
        """The uploaded collections, ``{collection: {name: class}}``; imported once per upload.

        :param ahead: loading before a test needs it: an incomplete result is not kept, because the
            missing dependency may still be installed before the first test
        """
        from adarelib.testset.testfunction import get_module_load_failures, import_basictest_subclasses

        with self._load_lock:
            directory = self.testfunctions_dir
            if self._testfunction_cache is not None and self._loaded_dir == directory:
                return self._testfunction_cache

            start_time = time.monotonic()
            importlib.invalidate_caches()  # packages installed since the last attempt
            loaded = import_basictest_subclasses(directory=directory)
            log.info(f"Loaded {len(loaded)} testfunction modules in {time.monotonic() - start_time:.2f}s")

            # Go on: the tests that run may not need a failed module
            failures = get_module_load_failures()
            for failure in failures.values():
                log.warning(f"Testfunction module not loaded: {failure.get_user_friendly_message()}")
            if ahead and failures:
                return loaded

            self._testfunction_cache, self._loaded_dir = loaded, directory
            return loaded

    async def _set_variables(self, websocket, variables: str):
        """Set variables for test execution."""
        log.info(f"Setting variables: {variables[:100]}...")
        try:
            new_variables = json.loads(variables)
            self.current_variables.update(new_variables)

            await self.send_event(websocket, EventType.LOG, {"message": f"Set {len(new_variables)} variables"})

            return {
                "status": "success",
                "message": f"Set {len(new_variables)} variables",
                "variables": self.current_variables,
            }
        except json.JSONDecodeError as e:
            log.error(f"Invalid JSON in variables: {e}")
            await self.send_event(websocket, EventType.ERROR, {"message": f"Invalid JSON format: {e}"})
            return {"status": "error", "message": f"Invalid JSON format: {e}"}
        except Exception as e:
            log.error(f"Unexpected variable setting error: {e}", exc_info=True)
            await self.send_event(websocket, EventType.ERROR, {"message": f"Variable setting failed: {e}"})
            return {"status": "error", "message": str(e)}

    def _execute_resolved_test_data(self, resolved_test_data: dict[str, Any]) -> dict[str, Any]:
        """Execute a test using pre-resolved test data."""
        try:
            # Validate resolved_test_data is not None
            if resolved_test_data is None:
                error_msg = "No test data provided - resolved_test_data is None"
                log.error(error_msg)
                # This is a system error, not a test failure
                from adarelib.event.event import TestResult

                return TestResult.error([error_msg])

            # Check if testfunctions directory is available
            if not self.testfunctions_dir or not self.testfunctions_dir.exists():
                error_msg = "No testfunctions directory available. Please upload testfunctions first."
                log.error(error_msg)
                # This is a system error, not a test failure
                from adarelib.event.event import TestResult

                return TestResult.error([error_msg])

            # Import test function class based on function name
            from adarelib.event.event import TestResult
            from adarelib.testset.testfunction import get_testclass_from_testfunction

            try:
                supported_tests = self._load_testfunctions()

            except ModuleNotFoundError as e:
                log.error(f"Critical error: Missing required module for testfunction loading: {e}", exc_info=True)
                return TestResult.execution_error(e, "Missing required module for testfunction system")

            except ImportError as e:
                log.error(f"Critical import error during testfunction loading: {e}", exc_info=True)
                return TestResult.execution_error(e, "Failed to import testfunction system")

            except (OSError, FileNotFoundError) as e:
                log.error(f"File system error loading testfunctions: {e}", exc_info=True)
                return TestResult.execution_error(e, "File system error loading testfunctions")

            function_name = resolved_test_data.get('function')
            if not function_name:
                return TestResult.error(["No test function specified"])

            # A playbook written for an older version: say what the name is now
            from adarelib.testset.renames import rename_problems

            renamed = rename_problems(function_name, resolved_test_data.get('parameter'))
            if renamed:
                return TestResult.error(renamed)

            # Get test class using the proper helper function
            test_class = get_testclass_from_testfunction(function_name, supported_tests)
            if not test_class:
                # Check if this is due to a failed module load
                from adarelib.testset.testfunction import get_module_load_failures

                if '.' in function_name:
                    collection_name = function_name.split('.', 1)[0]
                else:
                    collection_name = 'standard'

                load_failures = get_module_load_failures()
                if collection_name in load_failures:
                    failure = load_failures[collection_name]
                    error_msg = f"Test function '{function_name}' unavailable: {failure.get_user_friendly_message()}"
                    log.error(error_msg)

                    hints = load_failure_hints(failure.exception_type, failure.exception_message)
                    return TestResult.error([error_msg, *hints])
                return TestResult.error(not_found_messages(function_name, supported_tests))

            # Create test instance with required arguments
            test_name = resolved_test_data.get('name', 'unknown_test')
            test_description = resolved_test_data.get('description', '')

            # No complex timestamp processing - use resolved test data as-is
            processed_test_data = resolved_test_data

            try:
                # Create proper parameter instance using the test class's parameter class
                parameter_instance = None
                if 'parameter' in processed_test_data:
                    # Get parameter class from the test class's type annotations
                    import typing

                    type_hints = typing.get_type_hints(test_class)

                    if 'parameter' not in type_hints:
                        return TestResult.error([f"No parameter type annotation found for {test_class.__name__}"])

                    parameter_class = type_hints['parameter']
                    parameter_instance = parameter_class(**processed_test_data['parameter'])

                variable_metadata = processed_test_data.get('_VARIABLE_METADATA', {})
                test_instance = test_class(
                    name=test_name,
                    parameter=parameter_instance,
                    description=test_description,
                    variable_metadata=variable_metadata,
                )
            except Exception as e:
                log.error(f"Error creating test instance: {e}", exc_info=True)
                return TestResult.execution_error(e, f"Failed to create test instance for {function_name}")

            # Execute the test - this returns a TestResult object
            try:
                test_result = test_instance.test()
                if test_result is None:
                    return TestResult.error(["Test returned None result"])
                return test_result
            except Exception as e:
                # Test execution threw an exception - this is an ERROR, not a FAILED test
                log.error(f"Test execution threw exception: {e}")
                return TestResult.execution_error(e, f"Test {test_name} threw exception during execution")

        except Exception as e:
            # System-level exception during test setup/teardown
            log.error(f"System error executing resolved test data: {e}")
            from adarelib.event.event import TestResult

            return TestResult.execution_error(e, "System error during test execution")

    async def _run_test(self, websocket, test_name: str, resolved_test_data: dict):
        """Run a test with pre-resolved test data (variables already substituted)."""
        log.info(f"Running test: {test_name}")
        log.debug(f"Test '{test_name}' resolved_test_data: {resolved_test_data}")
        try:
            await self.send_event(websocket, EventType.TEST_START, {"test_name": test_name})

            # In a worker thread: a slow or hung test must not keep the agent from answering other calls
            test_result = await asyncio.to_thread(self._execute_resolved_test_data, resolved_test_data)

            # Use TestResultLogger to handle logging and formatting
            from adarevm.testing.result_logger import TestResultLogger

            TestResultLogger.log_test_result(test_name, test_result)
            result_data = TestResultLogger.format_result_for_response(test_name, test_result)

            await self.send_event(websocket, EventType.TEST_COMPLETE, {"test_name": test_name})
            log.info(f"Test execution completed: {test_name}")

            return {"status": "success", "message": f"Test '{test_name}' executed", "result": result_data}

        except Exception as e:
            log.error(f"Unexpected test error: {test_name}: {e}", exc_info=True)
            await self.send_event(websocket, EventType.TEST_FAILED, {"test_name": test_name, "error": str(e)})
            return {"status": "error", "message": str(e)}
