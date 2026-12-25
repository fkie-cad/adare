import asyncio
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path

import adare.backend.experiment.database as experiment_database
from adare.backend.experiment.event_listeners import (
    create_and_start_flow_console,
    release_flow_console,
    start_event_listeners,
    stop_event_listeners,
)
from adare.backend.experiment.run_options import apply_run_options
from adare.backend.experiment.run_setup import (  # noqa: F401
    _ensure_and_copy_adare_log_to_run_directory,
    _resolve_and_store_test_execution_mode,
    _setup_guest_to_host_test_executor,
    step_collect_system_info,
    step_connect_websocket,
    step_execute_experiment,
    step_execute_installations,
    step_execute_installations_via_qga,
    step_finalize,
    step_initialize,
    step_install_and_run_websocket_server,
    step_prepare_run_environment,
    step_remove_fake_experiment_run,
    step_setup_experiment_environment,
    step_shutdown_mcp_server,
    step_shutdown_ws,
    step_start_mcp_server,
    step_validate_integrity,
)
from adare.backend.experiment.run_tally import summary_arguments
from adare.backend.experiment.runctx import ExperimentConfig, ExperimentRunCtx
from adare.backend.experiment.stagectxmanager import StageCtxManager
from adare.backend.experiment.step_runner import ExperimentStepRunner
from adare.backend.experiment.vm_orchestrator import get_vm_orchestrator
from adare.exceptions import LoggedException
from adare.types.stages import (
    CleanupShutdownStage,
    ExperimentExecutionStage,
    ExperimentPreparationStage,
    SoftwareInstallationStage,
    VirtualMachineSetupStage,
)
from adarelib.constants import StatusEnum

log = logging.getLogger(__name__)

# Disable verbose MCP client logging to prevent base64 image flooding the log
logging.getLogger('mcp.client.streamable_http').setLevel(logging.WARNING)
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)


def _playbook_settings(project_path: Path, experiment_name: str):
    """The experiment playbook's ``settings``, or None when it has none or cannot be read.

    Best-effort: the playbook is parsed authoritatively later during setup, so a parse
    error here is not fatal, the defaults apply.
    """
    try:
        from adare.backend.experiment.directory import ExperimentDirectory
        from adare.types.playbook import parse_playbook

        exp_dir = ExperimentDirectory(project_path, experiment_name)
        if not exp_dir.playbookfile.exists():
            return None
        return getattr(parse_playbook(exp_dir.playbookfile), 'settings', None)
    except (FileNotFoundError, OSError, ValueError, KeyError, TypeError) as e:
        log.warning(f"Could not read the settings of the playbook: {e}")
        return None


def _playbook_settings_memory(project_path: Path, experiment_name: str) -> int | None:
    """``settings.vm_memory`` (MB) of the experiment playbook, if any."""
    return getattr(_playbook_settings(project_path, experiment_name), 'vm_memory', None)


def _guest_platform(project_path: Path, environment_name: str) -> str | None:
    """The platform the environment file names; None without a file or when it cannot be opened."""
    if not environment_name:
        return None
    from adare.backend.environment import database as environment_database
    from adare.types.environment import parse_environment_file

    try:
        environment_file = environment_database.get_environment_path_by_project_and_name(project_path, environment_name)
        return parse_environment_file(environment_file).os.platform if environment_file else None
    except (FileNotFoundError, OSError) as e:
        # Only file system related errors, not environment validation errors
        log.warning(f"Could not determine guest platform for memory defaults: {e}")
        return None


def _resolve_experiment_verdict(experiment_run, test_mode: bool, execution_success: bool) -> tuple[bool, dict]:
    """Resolve the success verdict for an experiment run.

    A "smoke run" (verify-vm and similar) declares no abstract tests and is
    invoked with test=False. For these, the playbook completing without an
    unhandled error is the verdict — applying a test-suite verdict here can
    falsely report failure when there were never tests to satisfy.

    For full test runs (test=True or any experiment with abstract tests),
    keep the strict result_status == SUCCESS rule so missing or failed test
    coverage is never silently green-lit.

    Returns (success, diagnostics) where diagnostics carries the inputs to
    the decision so they can be logged at a single grep-friendly site.
    """
    abstract_tests_count = 0
    test_events_count = 0
    result_status = None
    experiment_loaded = False

    if experiment_run is not None:
        try:
            if experiment_run.experiment is not None:
                experiment_loaded = True
                abstract_tests_count = len(experiment_run.experiment.abstract_tests or [])
            test_events_count = len(experiment_run.tests or [])
            result_status = experiment_run.result_status
        except Exception:
            # Session-boundary or lazy-load failure on a relationship — leave
            # counts at zero and result_status as None so the smoke gate can
            # still trigger when test_mode is False.
            pass

    is_smoke_run = (not test_mode) and abstract_tests_count == 0

    if is_smoke_run:
        success = bool(execution_success)
    else:
        # WARNING is pass-with-warning: a passing verdict, reported distinctly.
        # INCONCLUSIVE (an unproven absence) is not a pass, but is not called a failure either.
        success = result_status in (StatusEnum.SUCCESS, StatusEnum.WARNING)

    verdict = "SUCCESS" if success else "FAILED"
    if not success and result_status == StatusEnum.INCONCLUSIVE:
        verdict = "INCONCLUSIVE"
    diagnostics = {
        "verdict": verdict,
        "smoke_mode": is_smoke_run,
        "test_mode": test_mode,
        "run_found": experiment_run is not None,
        "experiment_loaded": experiment_loaded,
        "abstract_tests": abstract_tests_count,
        "test_events": test_events_count,
        "result_status": str(result_status) if result_status is not None else None,
        "execution_success": bool(execution_success),
    }
    return success, diagnostics


async def _recompute_run_tally(experiment_run_context):
    """Rebuild the executed-work tally for a finished run from its event rows.

    Waits for the batching DB writer to drain first, otherwise the last few events
    of the run may not be readable yet. Both the drain and the query are pushed to
    a worker thread so the event loop is not blocked. Returns ``None`` when the
    tally cannot be produced, leaving the caller on the in-memory counters.
    """
    from adare.backend.events.listener import drain_db_operations
    from adare.backend.experiment.run_tally import tally_from_database

    project_path = experiment_run_context.project_directory.path
    run_ulid = experiment_run_context.experiment_run_ulid

    def _drain_and_tally():
        drain_db_operations()
        return tally_from_database(project_path, run_ulid)

    try:
        return await asyncio.get_running_loop().run_in_executor(None, _drain_and_tally)
    except (AttributeError, OSError, RuntimeError, ValueError) as e:
        log.warning(f"Could not recompute the run tally for {run_ulid}: {e}")
        return None


async def experiment_run(
    project_path: Path,
    experiment_name: str,
    environment_name: str,
    disable_printing: bool = False,
    test: bool = True,
    debug_screenshots: bool = False,
    preserve_snapshot: bool = False,
    runlog: bool = True,
    vm_memory: int = None,
    vm_cpus: int = None,
    gui_mode: str = None,
    test_exec_mode: str = None,
    backend: str | None = None,
    diff: bool = None,
    diff_mode: str = 'auto',
    export_disk_image: bool = None,
    capture_pcap: bool = None,
    filter_pcap: bool | None = None,
    export_memory_dump: bool = None,
    allow_emulation: bool = False,
    file_log_level: int = logging.INFO,
    run_ulid: str | None = None,
    verdict_out: dict | None = None,
):
    """Run one experiment on one environment.

    Returns ``(was_interrupted, was_successful)``. Pass a dict as ``verdict_out`` to also
    receive the verdict diagnostics (``verdict`` is SUCCESS, FAILED or INCONCLUSIVE);
    :func:`run_status` turns them into a :class:`StatusEnum`.
    """
    import signal

    log.info(f"Starting experiment run {experiment_name} in project {project_path}")

    # Create the experiment context and initialize it.
    config = ExperimentConfig(
        project_path=project_path,
        experiment_name=experiment_name,
        environment_name=environment_name,
        preserve_snapshot=preserve_snapshot,
        runlog=runlog,
        test_mode=test,
        allow_emulation=allow_emulation,
        file_log_level=file_log_level,
    )

    apply_run_options(
        config,
        {
            'vm_memory': vm_memory,
            'vm_cpus': vm_cpus,
            'gui_mode_override': gui_mode,
            'test_mode_override': test_exec_mode,
            'backend': backend,
            'enable_diff': diff,
            'diff_mode': diff_mode,
            'export_disk_image': export_disk_image,
            'capture_pcap': capture_pcap,
            'filter_pcap': filter_pcap,
            'export_memory_dump': export_memory_dump,
        },
        settings=_playbook_settings(project_path, experiment_name),
        guest_platform=_guest_platform(project_path, environment_name),
    )

    experiment_run_context = ExperimentRunCtx(config)
    # Respect the --debug-screenshots CLI flag (default: False unless flag is provided)
    experiment_run_context.debug_screenshots = debug_screenshots
    experiment_run_context.test_mode = test  # Store test mode flag (default: True for test mode)
    if test:
        step_initialize(experiment_run_context, fake=True, run_ulid=run_ulid)  # Test mode: creates fake run
    else:
        step_initialize(experiment_run_context, run_ulid=run_ulid)  # Production mode: creates real run
    assert experiment_run_context.experiment_run_ulid is not None  # set by step_initialize

    # Create an asyncio Event to signal shutdown.
    stop_event = asyncio.Event()

    # Create a separate threading Event specifically for user interruption (Ctrl-C)
    user_interrupt_event = threading.Event()

    # Add the user interrupt event to the context so step functions can use it
    experiment_run_context.user_interrupt_event = user_interrupt_event

    # Number of termination signals seen so far. The first asks for a graceful
    # wind-down; the second gives up on it and destroys the guest outright.
    termination_signals = 0

    def handle_termination_signal(signum: int):
        """Wind the run down on SIGINT/SIGTERM/SIGHUP.

        Registering SIGTERM and SIGHUP here (not just SIGINT) is the whole point:
        with their default disposition the interpreter dies immediately, the
        ``finally`` below never runs, ``vm_manager.stop_vm`` is never reached, and
        the guest's QEMU — forked by libvirt, never a child of ours — simply
        reparents to PID 1 and keeps running. That was observed directly: SIGTERM
        killed a run's CLI in under 2 s and left its VM live.

        SIGHUP for the same reason one step removed: a closed terminal or a killed
        parent shell would otherwise leak a VM per session.
        """
        nonlocal termination_signals
        termination_signals += 1
        name = signal.Signals(signum).name

        if termination_signals == 1:
            log.info(f"{name} received. Stopping experiment run...")
            user_interrupt_event.set()  # Signal user interruption
            experiment_run_context.stop_event.set()  # Signal the context's stop event.
            stop_event.set()  # Signal the asyncio stop event.
            log.info('handle: send stop events')
            return

        # Second signal: the operator is not waiting any longer, and the next one
        # may well be SIGKILL — which we cannot intercept at all. Destroy the
        # domain NOW so the guest cannot outlive us.
        #
        # Deliberately not done on the first signal: the graceful path is still
        # inside retrieve_artifacts / perform_host_diff, both of which need the
        # guest alive (QGA and VirtioFS pull files out of a running VM). Killing it
        # there would trade a leaked VM for a run with no evidence — strictly
        # worse for a forensic tool. So: first signal collects the artifacts,
        # second signal forfeits them.
        log.warning(f"Second {name} received — skipping graceful wind-down and destroying the VM domain(s) immediately")
        from adare.hypervisor.qemu.run_resources import destroy_run_domain

        # Multi-machine runs have one VM per machine key (not just the primary/None
        # one `experiment_run_context.vm_name` would read) -- destroy every one so a
        # second SIGTERM cannot leak a sibling VM.
        for machine_ctx in experiment_run_context.machines.values():
            destroy_run_domain(machine_ctx.vm_name)

        # Hand the signal back to the default handler so a third one, or an
        # unwinding that is itself wedged, still terminates the process.
        try:
            loop.remove_signal_handler(signum)
        except (RuntimeError, ValueError) as e:
            log.debug(f"Could not restore default disposition for {name}: {e}")

    # Register the handler for every signal a supervisor, shell or operator might
    # realistically use to stop the run. SIGKILL is intentionally absent: it cannot
    # be caught, which is exactly why the second-signal destroy above exists.
    #
    # SIGHUP via getattr because it does not exist on Windows; a missing signal is
    # simply one fewer leak vector to cover, not an error.
    loop = asyncio.get_running_loop()
    installed_signals: list[int] = []
    for _sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, 'SIGHUP', None)):
        if _sig is None:
            continue
        try:
            loop.add_signal_handler(_sig, handle_termination_signal, _sig)
            installed_signals.append(_sig)
        except (NotImplementedError, RuntimeError, ValueError) as e:
            # Not the main thread, or the platform has no such signal. A run that
            # cannot install a handler is still a valid run — it just loses the
            # emergency VM teardown, so say so rather than failing.
            log.warning(f"Could not install handler for signal {_sig}: {e}")

    # Create and start the flow console.
    flow_console = create_and_start_flow_console(
        experiment_run_context.experiment_run_ulid, disable_printing, user_interrupt_event
    )

    # Start experiment timer header row
    if not disable_printing:
        flow_console.start_experiment_timer(experiment_name)

    # Add small delay to let Rich console settle before starting stages
    await asyncio.sleep(0.1)
    log.debug("Flow console started, proceeding with event listeners")

    # Start event listeners BEFORE any stages begin to ensure all events are captured
    start_event_listeners(experiment_run_context.experiment_run_ulid)

    # Create step runner to handle execution logic
    step_runner = ExperimentStepRunner(stop_event, user_interrupt_event)

    # --- Execution Flow ---
    vm_manager = None
    video_recorder = None
    run_monitor = None

    try:
        # Experiment Preparation Phase
        if not stop_event.is_set():
            with StageCtxManager(
                ExperimentPreparationStage(), experiment_run_context.experiment_run_ulid, event=user_interrupt_event
            ):
                initial_steps = [
                    step_setup_experiment_environment,
                    step_validate_integrity,
                    step_prepare_run_environment,
                ]
                await step_runner.run_steps_sequence(initial_steps, experiment_run_context)

        # Start computer vision (MCP) server as its own top-level step after prep
        # completes, so it renders as a clean sibling of "Preparing experiment"
        # rather than nested inside it. MCPServerManager is created earlier in
        # step_prepare_run_environment, so this ordering is safe.
        if not stop_event.is_set():
            await step_runner.run_async_step(step_start_mcp_server, experiment_run_context)

        # Create the VM lifecycle driver from the environment(s) resolved by
        # step_setup_experiment_environment. Single-VM playbooks (no `machines:`
        # key) get back a plain, unmodified VMLifecycleManager -- zero behavior
        # change. Multi-machine playbooks get a MultiVMOrchestrator fanning the
        # same calls out across one VMLifecycleManager per machine.
        vm_manager = get_vm_orchestrator(experiment_run_context)
        log.debug(f'Using VM driver: {type(vm_manager).__name__}')

        # Virtual Machine Setup Phase
        if not stop_event.is_set():
            with StageCtxManager(
                VirtualMachineSetupStage(), experiment_run_context.experiment_run_ulid, event=user_interrupt_event
            ):
                await step_runner.run_async_step(vm_manager.create_and_prepare_vm, experiment_run_context)
                await step_runner.run_async_step(vm_manager.setup_file_transfer, experiment_run_context)
                await step_runner.run_async_step(vm_manager.setup_networking, experiment_run_context)
                await step_runner.run_async_step(vm_manager.start_vm, experiment_run_context)

        # Measure what the run's VMs consume; capacity planning reads it back
        # (`adare system capacity`, the web UI's System page).
        if not stop_event.is_set():
            from adare.backend.system.run_monitor import start_run_monitor

            run_monitor = start_run_monitor(experiment_run_context)

        # Whole-run MP4 via ffmpeg (opt-in, ADARE_EXPERIMENT_VIDEO — no CLI flag
        # yet). QEMU-only: SPICE/QMP screendump are QEMU-specific capture paths.
        # Best-effort: a capture failure (missing ffmpeg/SpiceClientGLib, or the
        # SPICE display already busy) logs a warning and the experiment proceeds
        # unrecorded rather than failing the whole run.
        if not stop_event.is_set() and experiment_run_context.hypervisor_type == 'qemu':
            from adare.config.server import (
                AGENT_VIDEO_BACKEND,
                AGENT_VIDEO_FPS,
                EXPERIMENT_VIDEO,
                FFMPEG,
            )

            if EXPERIMENT_VIDEO and experiment_run_context.vm is not None:
                from adare.backend.experiment.execution.qemu_video_recorder import (
                    VideoUnavailable,
                )

                video_out = experiment_run_context.experiment_run_directory.path / 'run.mp4'
                try:
                    if AGENT_VIDEO_BACKEND == 'spice':
                        from adare.backend.experiment.execution.spice_video_recorder import (
                            SpiceVideoRecorder,
                        )

                        video_recorder = SpiceVideoRecorder(
                            experiment_run_context.vm, video_out, fps=AGENT_VIDEO_FPS, ffmpeg=FFMPEG
                        )
                    else:
                        from adare.backend.experiment.execution.qemu_video_recorder import (
                            QemuVideoRecorder,
                        )

                        video_recorder = QemuVideoRecorder(
                            experiment_run_context.vm, video_out, fps=AGENT_VIDEO_FPS, ffmpeg=FFMPEG
                        )
                    await video_recorder.start()
                except VideoUnavailable as exc:
                    log.warning(f"Could not start experiment video recording: {exc}")
                    video_recorder = None

        # Resolve test execution mode after VM is created
        if not stop_event.is_set():
            _resolve_and_store_test_execution_mode(experiment_run_context)

        # Software Installation Phase
        if not stop_event.is_set() and experiment_run_context.config.backend == 'hostside':
            # No agent to install, no QGA to run installations through: environment installations were
            # classified and staged into the overlay before first boot (see backend/hostside).
            log.info("Host-side backend: skipping adarevm installation, WebSocket connection and QGA installations")
        elif not stop_event.is_set():
            is_host_test_mode = experiment_run_context.test_execution_mode == 'host'
            is_host_gui_mode = experiment_run_context.config.gui_mode_override == 'host' or (
                experiment_run_context.config.gui_mode_override is None
                and experiment_run_context.hypervisor_type == 'qemu'
            )

            # In full host mode (both GUI and tests via host), skip agent entirely
            needs_agent = not (is_host_test_mode and is_host_gui_mode)

            with StageCtxManager(
                SoftwareInstallationStage(), experiment_run_context.experiment_run_ulid, event=user_interrupt_event
            ):
                if needs_agent:
                    await step_runner.run_async_step(step_install_and_run_websocket_server, experiment_run_context)
                    await step_runner.run_async_step(step_connect_websocket, experiment_run_context)
                    await step_runner.run_async_step(step_execute_installations, experiment_run_context)
                else:
                    log.info("Host mode: skipping adarevm agent installation and WebSocket connection")
                    await step_runner.run_async_step(step_execute_installations_via_qga, experiment_run_context)

        # Experiment Execution Phase
        if not stop_event.is_set():
            with StageCtxManager(
                ExperimentExecutionStage(), experiment_run_context.experiment_run_ulid, event=user_interrupt_event
            ):
                await step_runner.run_async_step(step_execute_experiment, experiment_run_context)

                # Collect system information after experiment execution (if enabled in playbook settings)
                await step_runner.run_async_step(step_collect_system_info, experiment_run_context)

        # Success: Mark experiment as finished if no exceptions occurred
        if not stop_event.is_set():
            log.info("Experiment completed successfully, marking as FINISHED")
            experiment_database.update_experiment_run_status(
                experiment_run_context.project_directory.path,
                experiment_run_context.experiment_run_ulid,
                StatusEnum.FINISHED,
            )
            # Update experiment timer to show completion
            if not disable_printing:
                flow_console.finish_experiment_timer(success=True)

    except LoggedException as e:
        # Handle structured exceptions - let them bubble up to exec_with_error_printing for consistent UX
        experiment_run_context.stop_event.set()
        log.info("LoggedException: send stop events")
        from adare.exceptions import LoggedErrorException

        status = StatusEnum.FAILED if isinstance(e, LoggedErrorException) else StatusEnum.INTERRUPTED
        experiment_database.update_experiment_run_status(
            experiment_run_context.project_directory.path,
            experiment_run_context.experiment_run_ulid,
            status,
        )
        # Update experiment timer to show failure
        if not disable_printing:
            flow_console.finish_experiment_timer(success=False)
        # Re-raise to be handled by exec_with_error_printing
        raise
    except Exception as e:
        # Intentionally broad: top-level experiment runner must catch any unexpected
        # exception to update DB status and trigger cleanup before re-raising.
        log.error(f"An unexpected error occurred: {e}", exc_info=True)
        experiment_run_context.stop_event.set()
        log.info("exception: send stop events")
        experiment_database.update_experiment_run_status(
            experiment_run_context.project_directory.path,
            experiment_run_context.experiment_run_ulid,
            StatusEnum.INTERRUPTED,
        )
        # Update experiment timer to show failure
        if not disable_printing:
            flow_console.finish_experiment_timer(success=False)
        # Re-raise unexpected exceptions too so they get proper exit codes
        raise
    finally:
        # Ensure shutdown procedures are executed.
        if not stop_event.is_set():
            experiment_run_context.stop_event.set()
            log.info("finally: send stop events")

        # Update database status if user interrupted
        if user_interrupt_event.is_set():
            log.info("User interrupt detected - updating experiment run status to INTERRUPTED")
            experiment_database.update_experiment_run_status(
                experiment_run_context.project_directory.path,
                experiment_run_context.experiment_run_ulid,
                StatusEnum.INTERRUPTED,
            )
            # Update experiment timer to show interruption
            if not disable_printing:
                flow_console.finish_experiment_timer(success=False)

        try:
            log.info("Starting cleanup and shutdown...")
            # Wrap cleanup in proper stage context (don't pass interrupt event - we want to show actual cleanup work)
            with StageCtxManager(CleanupShutdownStage(), experiment_run_context.experiment_run_ulid, event=None):
                await step_runner.run_cleanup_step(step_finalize, experiment_run_context, post_interrupt=True)
                await step_runner.run_cleanup_step(
                    step_shutdown_mcp_server, experiment_run_context, post_interrupt=True
                )
                await step_runner.run_cleanup_step(step_shutdown_ws, experiment_run_context, post_interrupt=True)

                # Finalize the video (idempotent) before the VM goes away.
                if video_recorder is not None:
                    await video_recorder.stop()

                if run_monitor is not None:
                    # Before the VM stops and its disk files are removed.
                    run_monitor.stop()

                if vm_manager:
                    # Memory only exists while QEMU is running, so the dump must happen
                    # BEFORE retrieve_artifacts/stop_vm below (which may themselves stop
                    # the VM depending on transfer mode) -- unlike host_diff/disk_export,
                    # which need the still-live overlay AFTER shutdown.
                    await step_runner.run_cleanup_step(
                        vm_manager.perform_memory_dump, experiment_run_context, post_interrupt=True
                    )
                    # Force shutdown by default for QEMU guests: the overlay is discarded
                    # on cleanup regardless (ephemeral run), so waiting up to 60s for a
                    # graceful ACPI shutdown buys nothing -- except when --preserve-snapshot
                    # keeps the overlay around, where a force-stop's guest-side
                    # uncleanliness could actually persist into the saved artifact.
                    force_shutdown = False
                    if experiment_run_context.hypervisor_type == 'qemu':
                        if experiment_run_context.config.preserve_snapshot:
                            log.info("Preserving snapshot: using graceful shutdown for QEMU VM")
                        else:
                            force_shutdown = True
                            log.info("Forcing shutdown for QEMU VM (ephemeral overlay, nothing to preserve)")

                    # Retrieve artifacts BEFORE stopping VM (critical for QGA/VirtioFS which need a running VM)
                    # The lifecycle strategy handles stop internally in the correct order per transfer mode
                    await step_runner.run_cleanup_step(
                        vm_manager.retrieve_artifacts,
                        experiment_run_context,
                        post_interrupt=True,
                        force_stop=force_shutdown,
                    )
                    # Safety net: stop VM if retrieve_artifacts didn't already (idempotent)
                    await step_runner.run_cleanup_step(
                        vm_manager.stop_vm, experiment_run_context, post_interrupt=True, force=force_shutdown
                    )
                    # QEMU has closed the pcap now: drop ADARE's own packets from it
                    await step_runner.run_cleanup_step(
                        vm_manager.perform_pcap_filter, experiment_run_context, post_interrupt=True
                    )
                    # Perform host-side diff AFTER VM stopped, BEFORE overlay cleanup
                    await step_runner.run_cleanup_step(
                        vm_manager.perform_host_diff, experiment_run_context, post_interrupt=True
                    )
                    # Disk image export needs the same still-live overlay as the diff above
                    await step_runner.run_cleanup_step(
                        vm_manager.perform_disk_export, experiment_run_context, post_interrupt=True
                    )
                    await step_runner.run_cleanup_step(
                        vm_manager.cleanup_vm, experiment_run_context, post_interrupt=True
                    )
            # Let background screenshot recompression finish before the run counts as done
            from adare.backend.experiment.screenshot_store import wait_for_pending

            await asyncio.to_thread(wait_for_pending)

            # The summary below reads the event rows: write (and show) every queued event first
            await asyncio.to_thread(stop_event_listeners, experiment_run_context.experiment_run_ulid)

            # Log enhanced experiment summary before stopping console
            # Get execution results and calculate overall statistics
            execution_result = getattr(experiment_run_context, 'execution_result', None)

            # Calculate total duration
            total_duration = None
            if hasattr(experiment_run_context, 'timestamp_start'):
                total_duration = (datetime.now(UTC) - experiment_run_context.timestamp_start).total_seconds()

            # Recompute the tally from the persisted events rather than from the
            # in-memory counters. execution_result only knows top-level actions —
            # a loop/block body, and every assertion inside it, is invisible there
            # (flow_control keeps child results locally and returns one aggregate
            # ActionResult), so a ten-iteration loop reported "Tests: 1/1 passed".
            # The event rows are also what an auditor would query.
            tally = await _recompute_run_tally(experiment_run_context)

            flow_console.log_experiment_summary(
                ulid=experiment_run_context.experiment_run_ulid,
                duration=total_duration,
                was_interrupted=user_interrupt_event.is_set(),
                postsetup_warnings=experiment_run_context.postsetup_warnings,
                **summary_arguments(tally, execution_result),
            )

            if test:
                # Test mode: this run is kept; older test runs beyond ADARE_TEST_RUNS_KEEP are removed below
                log.info(
                    f"Test mode run {experiment_run_context.experiment_run_ulid} completed and preserved for analysis"
                )
            # Print debug flow messages before stopping console
            # flow_console.print_debug_flow_messages()
            flow_console.stop()
            flow_console.print_final_output()  # Flush all messages to terminal for review
            release_flow_console(experiment_run_context.experiment_run_ulid)
        except Exception as e:
            # Intentionally broad: shutdown must not crash — any failure here
            # is logged and swallowed so the experiment still exits cleanly.
            log.error(f"Error during shutdown: {e}", exc_info=True)
            # Ensure the listeners and the console are stopped even if cleanup fails: the
            # console thread would keep the process alive
            try:
                stop_event_listeners(experiment_run_context.experiment_run_ulid)
                flow_console.stop()
                release_flow_console(experiment_run_context.experiment_run_ulid)
            except Exception as cleanup_error:
                # Intentionally broad: last-resort cleanup must not raise.
                log.error(f"Error stopping listeners and console during error cleanup: {cleanup_error}", exc_info=True)

        # Un-register our signal handlers. Necessary because experiment_run() is
        # NOT only a CLI entry point: batch_runner.py and the webapi service layer
        # both await it in-process, and a handler left behind would keep firing
        # into THIS run's closed-over context long after it finished — a batch's
        # second experiment would be stopped by setting the first one's events.
        #
        # Caveat worth knowing: asyncio's remove_signal_handler restores the
        # DEFAULT disposition, not whatever was installed before us. A host
        # process that had its own handler (uvicorn's graceful shutdown) does not
        # get it back. That is strictly better than the alternative — the process
        # stays killable — but it means the webapi should ultimately run
        # experiments out-of-process rather than in its own loop.
        for _sig in installed_signals:
            try:
                loop.remove_signal_handler(_sig)
            except (RuntimeError, ValueError) as e:
                log.debug(f"Could not remove handler for signal {_sig}: {e}")

    # Resolve the success verdict. For smoke/verify runs (test=False AND no
    # abstract tests on the experiment) trust the playbook completion signal.
    # For full test runs keep the strict result_status == SUCCESS rule so
    # missing/failed test coverage is never silently green-lit.
    execution_result = getattr(experiment_run_context, 'execution_result', None)
    execution_success = bool(getattr(execution_result, 'success', False))

    experiment_success = False
    diagnostics: dict = {
        "verdict": "FAILED",
        "smoke_mode": not test,
        "test_mode": test,
        "run_found": False,
        "experiment_loaded": False,
        "abstract_tests": 0,
        "test_events": 0,
        "result_status": None,
        "execution_success": execution_success,
        "lookup_error": None,
    }
    try:
        from adare.database.api.experiment import ExperimentApi
        from adare.database.models.project_models import ExperimentRun

        with ExperimentApi(experiment_run_context.project_directory.path) as api:
            experiment_run_row = (
                api._session.query(ExperimentRun)
                .filter(ExperimentRun.id == experiment_run_context.experiment_run_ulid)
                .first()
            )
            experiment_success, diagnostics = _resolve_experiment_verdict(
                experiment_run_row, test_mode=test, execution_success=execution_success
            )
    except (ValueError, KeyError, OSError) as e:
        log.error(f"Error checking experiment run status: {e}")
        diagnostics["lookup_error"] = repr(e)
        # Fallback: smoke runs can still pass on the playbook completion signal alone.
        if not test:
            experiment_success = execution_success
            diagnostics["verdict"] = "SUCCESS" if experiment_success else "FAILED"
            diagnostics["smoke_mode"] = True

    log.info(
        "experiment verdict resolved: "
        f"verdict={diagnostics['verdict']} smoke_mode={diagnostics['smoke_mode']} "
        f"test_mode={diagnostics['test_mode']} run_found={diagnostics['run_found']} "
        f"experiment_loaded={diagnostics['experiment_loaded']} "
        f"abstract_tests={diagnostics['abstract_tests']} test_events={diagnostics['test_events']} "
        f"result_status={diagnostics['result_status']} "
        f"execution_success={diagnostics['execution_success']} "
        f"lookup_error={diagnostics.get('lookup_error')} "
        f"run_ulid={experiment_run_context.experiment_run_ulid}"
    )

    # Generate forensic report after experiment completion
    try:
        # Check if forensic logging is enabled (default: True)
        forensic_enabled = True
        if (
            hasattr(experiment_run_context, 'playbook')
            and experiment_run_context.playbook
            and hasattr(experiment_run_context.playbook, 'settings')
            and experiment_run_context.playbook.settings
        ):
            forensic_enabled = experiment_run_context.playbook.settings.forensic_logging

        if forensic_enabled and hasattr(experiment_run_context, 'experiment_run_directory'):
            from adare.backend.experiment.forensic_reporter import generate_forensic_report_for_run

            forensic_log_path = experiment_run_context.experiment_run_directory.forensic_log_file

            log.info(f"Generating forensic report for run {experiment_run_context.experiment_run_ulid}")
            forensic_success = generate_forensic_report_for_run(
                experiment_run_context.experiment_run_ulid,
                forensic_log_path,
                experiment_run_context.project_directory.path,
            )

            if forensic_success:
                log.info(f"Forensic report generated: {forensic_log_path}")
            else:
                log.warning(f"Failed to generate forensic report for run {experiment_run_context.experiment_run_ulid}")
    except (OSError, ValueError, KeyError) as e:
        log.error(f"Error generating forensic report: {e}", exc_info=True)

    # Test-run retention: keep the ADARE_TEST_RUNS_KEEP newest test runs of this
    # experiment and environment (this one and the newest successful one included;
    # -1 = off). Never fails the run: the helper logs and keeps everything on errors.
    # Off the event loop: deleting run folders can take a while.
    if test and not experiment_run_context.config.dev_mode:
        from adare.backend.experiment.run_prune import apply_test_run_retention

        retention_message = await asyncio.to_thread(
            apply_test_run_retention,
            Path(project_path),
            experiment_name,
            experiment_run_context.experiment_run_ulid,
        )
        if retention_message and not disable_printing:
            from adare.console import console_print

            console_print(retention_message)

    if verdict_out is not None:
        verdict_out.update(diagnostics)
    # Return both interruption status and actual success status
    return user_interrupt_event.is_set(), experiment_success


def run_status(was_interrupted: bool, was_successful: bool, verdict: dict | None = None) -> StatusEnum:
    """The status to report for a finished ``experiment_run`` (``verdict``: its ``verdict_out``)."""
    if was_interrupted:
        return StatusEnum.INTERRUPTED
    if was_successful:
        return StatusEnum.SUCCESS
    if (verdict or {}).get('verdict') == 'INCONCLUSIVE':
        return StatusEnum.INCONCLUSIVE
    return StatusEnum.FAILED


#: Shown for an INCONCLUSIVE run: a negative test passed without proof that its actions took effect
INCONCLUSIVE_MESSAGE = (
    'Negative result unproven: an earlier action or control gave no proof of the act (see the test details)'
)
