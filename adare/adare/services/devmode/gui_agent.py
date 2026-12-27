"""DevMode service mixin: drive a session's VM with the vision-LLM GUI agent.

Exposes ``run_gui_agent`` which points :class:`GuiAgent` at an already-running
dev-session VM (``session.experiment_ctx.vm``) and, optionally, records a
replayable ADARE playbook. The vLLM endpoint/model/coord-space come from
``config.server`` (``VLLM_*`` / ``GUI_AGENT_*``) — so it works against any
OpenAI-compatible endpoint, including Ollama Cloud.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import nullcontext, suppress
from pathlib import Path

from adare.core.dto.devmode import (
    DevGuiAgentRequest,
    DevGuiAgentResult,
    DevGuiAuthorRequest,
)
from adare.core.result import Result

log = logging.getLogger(__name__)


def _grounding_next_steps(msg: str) -> list[str]:
    """Pick next-steps for a GROUNDING_ERROR by failure kind (from the message).

    A readiness *timeout* means the server launched fine but the model didn't
    finish loading in time — the fix is to pre-warm / grant more time / read the
    log, NOT to (re)install the backend. A process that *exited early* or *could
    not launch* is genuinely a missing/broken backend, so keep the install
    guidance for those.
    """
    if 'not ready within' in msg:
        return [
            'Pre-warm the weights once, then rerun: adare vlm pull-grounding',
            'Or allow more load time: ADARE_LOCATE_START_TIMEOUT=900 adare dev agent ...',
            'Read the server log named above to see how far the load got',
            'Or drop --ground to run without element grounding',
        ]
    return [
        'Install the backend: uv sync --extra grounding',
        'Or point ADARE_LOCATE_PYTHON at a venv that already has torch + the model deps',
        'Or attach to a running server via ADARE_LOCATE_URL',
        'Or drop --ground to run without element grounding',
    ]


class GuiAgentMixin:
    """Adds vision-LLM GUI-agent execution to :class:`DevModeService`."""

    def run_gui_agent(
        self,
        request: DevGuiAgentRequest,
        event_sink=None,
    ) -> Result[DevGuiAgentResult]:
        """Drive the session VM toward ``request.goal`` with the vision agent.

        ``event_sink`` is an optional plain-sync callable that receives the same
        progress events the rich ``Live`` display consumes (plus a one-off
        ``{'type':'run_dir', 'path': ...}`` event). It is passed as a separate
        argument (not a request field) because it is a live callable — the web
        server uses it to broadcast per-step activity over a websocket.
        """
        from adare.backend.experiment.execution.qemu_video_recorder import (
            VideoUnavailable,
        )
        from adare.backend.experiment.grounding.locate_process_manager import (
            GroundingUnavailable,
        )
        from adare.backend.experiment.vlm.exceptions import AgentError, VLMError

        try:
            result = asyncio.run(self._run_gui_agent_async(request, event_sink=event_sink))
            return Result.ok(result)
        except GroundingUnavailable as exc:  # --ground could not start (checked before RuntimeError)
            return Result.fail(
                'GROUNDING_ERROR',
                str(exc),
                _grounding_next_steps(str(exc)),
            )
        except VideoUnavailable as exc:  # --video needs ffmpeg (checked before RuntimeError)
            return Result.fail(
                'VIDEO_ERROR',
                str(exc),
                [
                    'Install ffmpeg (e.g. `brew install ffmpeg` / `apt install ffmpeg`)',
                    'Or point ADARE_FFMPEG at the ffmpeg binary',
                    'Or drop --video to run without recording the session',
                ],
            )
        except RuntimeError as exc:  # session/VM not found
            return Result.fail(
                'SESSION_NOT_FOUND',
                str(exc),
                ['Check active sessions with: adare dev list', 'Start one with: adare dev start -e <environment>'],
            )
        except VLMError as exc:
            return Result.fail(
                'VLM_ERROR',
                str(exc),
                [
                    'Verify ADARE_VLLM_BASE_URL / ADARE_VLLM_API_KEY / ADARE_VLLM_MODEL',
                    'Run the preflight: adare vlm doctor',
                ],
            )
        except AgentError as exc:
            return Result.fail(
                'AGENT_ERROR',
                str(exc),
                [
                    'The agent hit a budget or stall limit — inspect the screenshot report',
                    'Try a clearer --goal or raise --max-steps',
                ],
            )

    async def _run_gui_agent_async(
        self,
        request: DevGuiAgentRequest,
        event_sink=None,
    ) -> DevGuiAgentResult:
        from adare.backend.experiment.execution.qemu_host_gui_executor import QEMUHostGUIExecutor
        from adare.backend.experiment.execution.qemu_video_recorder import QemuVideoRecorder
        from adare.backend.experiment.vlm import (
            AgentProgressReporter,
            GuiAgent,
            PlanningAgent,
            PlaybookRecorder,
            VLMClient,
            run_acceptance_checks,
        )
        from adare.backend.experiment.vlm.effect_choice import screen_search
        from adare.config.server import (
            AGENT_CHECKER_API_KEY,
            AGENT_CHECKER_BASE_URL,
            AGENT_CHECKER_MODEL,
            AGENT_PLAN,
            AGENT_PLAN_REPLAN_LIMIT,
            AGENT_PLAN_RETRY_LIMIT,
            AGENT_PLANNER_API_KEY,
            AGENT_PLANNER_BASE_URL,
            AGENT_PLANNER_MODEL,
            AGENT_PROGRESS,
            AGENT_REPAIR_MODEL,
            AGENT_SUBGOAL_MAX_STEPS,
            AGENT_SUBGOAL_STALL_LIMIT,
            AGENT_VIDEO,
            AGENT_VIDEO_BACKEND,
            AGENT_VIDEO_FPS,
            FFMPEG,
            GUI_AGENT_DECISION_RETRIES,
            GUI_AGENT_MAX_STEPS,
            GUI_AGENT_STALL_LIMIT,
            GUI_AGENT_WALL_CLOCK_SECONDS,
            LOCATE_CLICK,
            LOCATE_CROP_MARGIN,
            LOCATE_CROP_MIN,
            VLLM_API_KEY,
            VLLM_BASE_URL,
            VLLM_COORD_SPACE,
            VLLM_MODEL,
            VLLM_TIMEOUT,
        )

        session = await self._manager.get_or_restore_session(request.session_id)
        if not session:
            raise RuntimeError(f"Dev session '{request.session_id}' not found or could not be restored")
        ctx = session.experiment_ctx
        vm = getattr(ctx, 'vm', None) if ctx else None
        if vm is None:
            raise RuntimeError(f"Dev session '{request.session_id}' has no running VM")

        client = VLMClient(
            base_url=VLLM_BASE_URL,
            model=VLLM_MODEL,
            api_key=VLLM_API_KEY,
            timeout=VLLM_TIMEOUT,
        )
        executor = QEMUHostGUIExecutor(vm=vm)

        # Optional cheaper model for text-only JSON-repair of malformed
        # decisions (same endpoint/key). Empty -> the agent reuses the main
        # client text-only, which is already far cheaper than a vision decision.
        repair_client = None
        if AGENT_REPAIR_MODEL:
            repair_client = VLMClient(
                base_url=VLLM_BASE_URL, model=AGENT_REPAIR_MODEL, api_key=VLLM_API_KEY, timeout=VLLM_TIMEOUT
            )
            log.info('Decision-repair model enabled: %s', AGENT_REPAIR_MODEL)

        recorder, run_dir = self._setup_recorder(request, ctx, PlaybookRecorder)
        # Persist the RAM this run boots at into the recorded playbook's
        # settings, so a successful run's playbook replays at a size known to
        # work (restart_vm bumps this value if the model resizes mid-run).
        if recorder is not None and ctx and getattr(ctx, 'config', None):
            working_mb = getattr(ctx.config, 'vm_memory', None)
            if working_mb:
                recorder.set_vm_memory(working_mb)

        # Observability / capture. Progress defaults to the config value for
        # non-CLI callers (the CLI already resolves a TTY-aware default); video
        # is off unless requested. A video run needs a directory for run.mp4 —
        # fall back to a temp dir when neither -o nor a run directory gave us one.
        effective_progress = request.progress if request.progress is not None else AGENT_PROGRESS
        want_video = request.video if request.video is not None else AGENT_VIDEO
        video_backend = request.video_backend or AGENT_VIDEO_BACKEND
        if want_video:
            # Fail fast — before grounding/VM work — on whichever backend was picked.
            if video_backend == 'spice':
                from adare.backend.experiment.execution.spice_video_recorder import (
                    SpiceVideoRecorder,
                )

                SpiceVideoRecorder.ensure_ffmpeg(FFMPEG)
                SpiceVideoRecorder.ensure_spice_client()
            else:
                QemuVideoRecorder.ensure_ffmpeg(FFMPEG)
        # A video run needs a directory for run.mp4; a web run (event_sink) needs
        # one so per-step screenshots are persisted for the browser to fetch.
        if (want_video or event_sink is not None) and run_dir is None:
            import tempfile

            run_dir = Path(tempfile.gettempdir()) / f'adare_agent_run_{request.session_id[:8]}'

        # Tell the sink where step_NNN.png files will land, so an image endpoint
        # can serve them. Sent once, before the loop; never raises out.
        if event_sink is not None and run_dir is not None:
            try:
                event_sink({'type': 'run_dir', 'path': str(run_dir)})
            except (ValueError, RuntimeError, TypeError, KeyError, OSError) as exc:
                log.debug('event_sink run_dir notification failed: %s', exc)

        # Element grounding (attach / auto-start / off) — see :meth:`_setup_grounding`.
        locate_client, locate_manager = self._setup_grounding(request, run_dir)

        # LLM-invokable "restart the VM (optionally with more RAM)" capability.
        # The VLM package never imports the devmode session, so this is injected
        # as a closure over the live ``session`` (mirroring the checkpoint /
        # restore / verify injection in ``_run_planning_agent``). After the cold
        # reboot the host executor is re-pointed at the rebuilt domain and the
        # recorder's actions are reset (keeping the persisted vm_memory).
        async def restart_vm(memory_mb: int | None = None) -> str:
            from adare.backend.experiment.vlm.exceptions import AgentError

            res = await session.restart_with_memory(memory_mb)
            if not res.success:
                reason = res.error.message if res.error else 'unknown error'
                raise AgentError(f'Could not restart VM with more memory: {reason}')
            agent.executor = QEMUHostGUIExecutor(vm=session.experiment_ctx.vm)
            working_mb = getattr(session.experiment_ctx.config, 'vm_memory', memory_mb)
            if recorder is not None:
                recorder.reset_recorded_actions()
                if working_mb:
                    recorder.set_vm_memory(working_mb)
            log.info('restart_vm: VM back up at %s MB', working_mb)
            return f'VM restarted at {working_mb} MB'

        agent = GuiAgent(
            executor,
            client,
            request.goal,
            recorder=recorder,
            run_dir=run_dir,
            coord_space=VLLM_COORD_SPACE,
            locate_client=locate_client,
            locate_click=LOCATE_CLICK,
            locate_crop_margin=LOCATE_CROP_MARGIN,
            locate_crop_min=LOCATE_CROP_MIN,
            max_steps=request.max_steps or GUI_AGENT_MAX_STEPS,
            stall_limit=request.stall_limit or GUI_AGENT_STALL_LIMIT,
            wall_clock_seconds=GUI_AGENT_WALL_CLOCK_SECONDS,
            interactive=request.interactive,
            decision_retry_limit=GUI_AGENT_DECISION_RETRIES,
            repair_client=repair_client,
            restart_vm=restart_vm,
        )
        cv_server = getattr(ctx, 'mcp_server', None)
        if cv_server and getattr(cv_server, 'server_url', None):
            agent.search = screen_search(cv_server.server_url)

        # Live per-step display (rich table + reasoning panel). Wired as an
        # agent progress sink and entered as a context manager around the run
        # below. A web ``event_sink`` (if any) is fanned out alongside it, so a
        # single run can drive both the terminal display and a browser view.
        reporter = None
        sinks = []
        if effective_progress:
            from adare.console import console

            reporter = AgentProgressReporter(request.goal, console=console, show_reasoning=request.reasoning)
            sinks.append(reporter.on_event)
        if event_sink is not None:
            sinks.append(event_sink)
        if sinks:
            agent.progress = lambda e: [s(e) for s in sinks]

        # Whole-run MP4 via ffmpeg. start() raises VideoUnavailable if ffmpeg is
        # missing (mapped to VIDEO_ERROR by run_gui_agent). Stopped in finally so
        # the clip is finalized on success, failure, or interrupt.
        video_recorder = None
        video_path: Path | None = None
        if want_video:
            if video_backend == 'spice':
                from adare.backend.experiment.execution.spice_video_recorder import (
                    SpiceVideoRecorder,
                )

                video_recorder = SpiceVideoRecorder(vm, run_dir / 'run.mp4', fps=AGENT_VIDEO_FPS, ffmpeg=FFMPEG)
            else:
                video_recorder = QemuVideoRecorder(vm, run_dir / 'run.mp4', fps=AGENT_VIDEO_FPS, ffmpeg=FFMPEG)

        # Cooperative graceful Ctrl-C: SIGINT flips the agent's stop flag AND
        # cancels the in-flight run task, so a step blocked on a slow VLM call,
        # screenshot capture or grounding request is interrupted immediately
        # instead of only being noticed at the next loop-top check. The agent
        # classes swallow their own cancellation (see GuiAgent/PlanningAgent
        # ``run``/``execute_subgoal``) and finalize the partial playbook/report
        # as usual; the finally below still tears down video + grounding. The
        # VM is left running (DB-restorable), so the same session can be driven
        # from another `adare dev …` command. A second Ctrl-C force-exits in
        # case cleanup itself is stuck (e.g. grounding server not acknowledging
        # SIGTERM, ffmpeg not exiting).
        loop = asyncio.get_running_loop()
        main_task = asyncio.current_task()
        sigint_count = 0
        sigint_installed = False

        def _on_sigint():
            nonlocal sigint_count
            sigint_count += 1
            agent.request_stop()
            if sigint_count == 1:
                print('\nInterrupting — finishing the current step and saving the playbook/report ...')
                main_task.cancel()
            else:
                print('\nForced exit (cleanup was still in progress).')
                os._exit(130)

        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            sigint_installed = True
        except (NotImplementedError, RuntimeError, ValueError) as exc:
            log.debug('Could not install SIGINT handler (%s); Ctrl-C will not finalize', exc)

        # Iterative plan/verify/backtrack mode (flag-gated; off by default). When
        # off, today's whole-goal reactive run is used untouched.
        planning = request.planning if request.planning is not None else AGENT_PLAN
        try:
            if video_recorder is not None:
                await video_recorder.start()
            with reporter or nullcontext():
                if planning:
                    res = await self._run_planning_agent(
                        session,
                        agent,
                        request,
                        planner_client=VLMClient(
                            base_url=AGENT_PLANNER_BASE_URL or VLLM_BASE_URL,
                            model=AGENT_PLANNER_MODEL or VLLM_MODEL,
                            api_key=AGENT_PLANNER_API_KEY or VLLM_API_KEY,
                            timeout=VLLM_TIMEOUT,
                        ),
                        checker_client=VLMClient(
                            base_url=AGENT_CHECKER_BASE_URL or VLLM_BASE_URL,
                            model=AGENT_CHECKER_MODEL or VLLM_MODEL,
                            api_key=AGENT_CHECKER_API_KEY or VLLM_API_KEY,
                            timeout=VLLM_TIMEOUT,
                        ),
                        run_acceptance_checks=run_acceptance_checks,
                        planning_agent_cls=PlanningAgent,
                        host_executor_cls=QEMUHostGUIExecutor,
                        retry_limit=AGENT_PLAN_RETRY_LIMIT,
                        replan_limit=AGENT_PLAN_REPLAN_LIMIT,
                        subgoal_max_steps=AGENT_SUBGOAL_MAX_STEPS,
                        subgoal_stall_limit=AGENT_SUBGOAL_STALL_LIMIT,
                    )
                else:
                    res = await agent.run()
            # Finalize the video before building the result so its path is
            # included; the finally re-stops (idempotent) on the error path.
            if video_recorder is not None:
                video_path = await video_recorder.stop()
            return DevGuiAgentResult(
                success=res.success,
                reason=res.reason,
                steps=len(res.steps),
                summary=res.summary,
                playbook_path=str(res.playbook_path) if res.playbook_path else None,
                report_path=str(res.report_path) if res.report_path else None,
                video_path=str(video_path) if video_path else None,
            )
        finally:
            # Finalize the video (idempotent) even on failure / interrupt.
            if video_recorder is not None:
                await video_recorder.stop()
            # Always tear down a server *we* auto-started (attach/no-op otherwise),
            # whether the run succeeded, failed, or raised.
            if locate_manager is not None:
                locate_manager.stop()
            if sigint_installed:
                with suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(signal.SIGINT)

    @staticmethod
    def _setup_recorder(request, ctx, playbook_recorder_cls):
        """Resolve the playbook recorder + run directory for this run.

        With ``request.output_file`` set, records a standalone playbook and puts
        the run artifacts beside it; otherwise (no ``-o``) reuses the dev
        session's experiment run directory when it has one. Returns
        ``(recorder_or_None, run_dir_or_None)``.
        """
        if request.output_file:
            out = Path(request.output_file)
            recorder = playbook_recorder_cls(out, goal=request.goal)
            return recorder, out.parent / f'{out.stem}_run'
        if ctx and getattr(ctx, 'experiment_run_directory', None):
            return None, Path(ctx.experiment_run_directory.path) / 'gui_agent'
        return None, None

    def _setup_grounding(self, request, run_dir):
        """Resolve element grounding to a (locate_client, locate_manager) pair.

        Effective when explicitly requested (``--ground``), when
        ``ADARE_LOCATE_AUTOSTART`` is on, or (back-compat) when
        ``ADARE_LOCATE_URL`` is already set; ``--no-ground`` forces it off. With
        a URL configured we attach to that server; otherwise ``--ground``
        auto-starts (and the caller later tears down) the vendored
        LocateAnything server. Returns ``(None, None)`` when grounding is off.
        """
        from adare.config.server import (
            LOCATE_AUTOSTART,
            LOCATE_MODE,
            LOCATE_MODEL_PATH,
            LOCATE_PORT,
            LOCATE_PYTHON,
            LOCATE_START_TIMEOUT,
            LOCATE_URL,
        )

        want_ground = request.grounding
        if want_ground is None:
            want_ground = LOCATE_AUTOSTART or bool(LOCATE_URL)
        if not want_ground:
            return None, None

        locate_manager = None
        if LOCATE_URL:
            locate_url = LOCATE_URL
            log.info('LocateAnything grounding: attaching to configured %s', LOCATE_URL)
        else:
            from adare.backend.experiment.grounding.locate_process_manager import (
                LocateGroundingManager,
            )

            locate_manager = LocateGroundingManager(
                port=LOCATE_PORT,
                model_path=LOCATE_MODEL_PATH or None,
                python_exe=LOCATE_PYTHON or None,
                start_timeout=LOCATE_START_TIMEOUT,
                log_file=(run_dir / 'locate_server.log') if run_dir else None,
            )
            locate_url = locate_manager.start()

        from adare.backend.experiment.grounding import LocateAnythingClient

        locate_client = LocateAnythingClient(locate_url, mode=LOCATE_MODE)
        log.info('LocateAnything grounding enabled via %s', locate_url)
        return locate_client, locate_manager

    async def _run_planning_agent(
        self,
        session,
        agent,
        request,
        *,
        planner_client,
        checker_client,
        run_acceptance_checks,
        planning_agent_cls,
        host_executor_cls,
        retry_limit,
        replan_limit,
        subgoal_max_steps,
        subgoal_stall_limit,
    ):
        """Wrap the session's VM ops as async callables and run the PlanningAgent.

        The VLM package never imports the devmode session, so the checkpoint /
        restore / verify capabilities are injected here as closures over the live
        ``session``. After a restore the host GUI executor is re-pointed at the
        (refreshed) domain so the reactive loop keeps screenshotting/clicking.
        """
        from adare.backend.experiment.vlm.exceptions import AgentError

        def _err(res) -> str:
            return res.error.message if res.error else 'unknown error'

        async def checkpoint(name: str) -> None:
            res = await session.create_checkpoint(name, 'planning-agent sub-goal')
            if not res.success:
                raise AgentError(f'Could not checkpoint before sub-goal: {_err(res)}')

        async def restore(name: str) -> None:
            res = await session.restore_checkpoint(name)
            if not res.success:
                raise AgentError(f'Could not restore checkpoint {name!r}: {_err(res)}')
            # The restore tears down/rebuilds the VM domain + in-VM agent; the
            # session's context.vm is the source of truth, so re-point the host
            # executor at it before the reactive loop resumes.
            agent.executor = host_executor_cls(vm=session.experiment_ctx.vm)

        async def verify(statement: str) -> tuple[bool, str]:
            result = await run_acceptance_checks(
                session.experiment_ctx.vm,
                {'visual': [statement]},
                client=checker_client,
            )
            reason = '; '.join(c['reason'] for c in result.checks if not c['passed']) or 'all checks passed'
            return result.passed, reason

        planner = planning_agent_cls(
            agent,
            planner_client,
            checkpoint=checkpoint,
            restore=restore,
            verify=verify,
            retry_limit=retry_limit,
            replan_limit=replan_limit,
            subgoal_max_steps=subgoal_max_steps,
            subgoal_stall_limit=subgoal_stall_limit,
        )
        return await planner.run()

    # -- text authoring -----------------------------------------------------

    def run_gui_author(self, request: DevGuiAuthorRequest) -> Result[DevGuiAgentResult]:
        """Author a playbook from human text steps against the session VM."""
        from adare.backend.experiment.vlm.exceptions import AgentError

        try:
            result = asyncio.run(self._run_gui_author_async(request))
            return Result.ok(result)
        except RuntimeError as exc:  # session/VM not found
            return Result.fail(
                'SESSION_NOT_FOUND',
                str(exc),
                ['Check active sessions with: adare dev list', 'Start one with: adare dev start -e <environment>'],
            )
        except AgentError as exc:
            return Result.fail(
                'AGENT_ERROR',
                str(exc),
                ['Inspect the step screenshots under the run directory'],
            )

    async def _run_gui_author_async(self, request: DevGuiAuthorRequest) -> DevGuiAgentResult:
        from adare.backend.experiment.execution.qemu_host_gui_executor import QEMUHostGUIExecutor
        from adare.backend.experiment.vlm import PlaybookRecorder, TextAuthorDriver
        from adare.backend.experiment.vlm.exceptions import AgentError
        from adare.config.server import (
            LOCATE_CROP_MARGIN,
            LOCATE_CROP_MIN,
            LOCATE_MODE,
            LOCATE_URL,
            VLLM_COORD_SPACE,
        )

        session = await self._manager.get_or_restore_session(request.session_id)
        if not session:
            raise RuntimeError(f"Dev session '{request.session_id}' not found or could not be restored")
        ctx = session.experiment_ctx
        vm = getattr(ctx, 'vm', None) if ctx else None
        if vm is None:
            raise RuntimeError(f"Dev session '{request.session_id}' has no running VM")

        executor = QEMUHostGUIExecutor(vm=vm)

        locate_client = None
        if LOCATE_URL:
            from adare.backend.experiment.grounding import LocateAnythingClient

            locate_client = LocateAnythingClient(LOCATE_URL, mode=LOCATE_MODE)
            log.info('LocateAnything grounding enabled via %s', LOCATE_URL)
        else:
            log.warning(
                'ADARE_LOCATE_URL is not set — described clicks cannot be '
                'grounded; use `click @x,y ...` for explicit coordinates'
            )

        recorder = None
        run_dir: Path | None = None
        if request.output_file:
            out = Path(request.output_file)
            recorder = PlaybookRecorder(out, goal='Authored from text')
            run_dir = out.parent / f'{out.stem}_run'
        elif ctx and getattr(ctx, 'experiment_run_directory', None):
            run_dir = Path(ctx.experiment_run_directory.path) / 'gui_author'

        driver = TextAuthorDriver(
            executor,
            recorder=recorder,
            run_dir=run_dir,
            locate_client=locate_client,
            coord_space=VLLM_COORD_SPACE,
            locate_crop_margin=LOCATE_CROP_MARGIN,
            locate_crop_min=LOCATE_CROP_MIN,
        )

        if request.script:
            res = await driver.run_script(request.script)
        elif request.interactive:
            res = await driver.run_interactive()
        else:
            raise AgentError('No script provided and not interactive — nothing to author')

        return DevGuiAgentResult(
            success=res.success,
            reason=res.reason,
            steps=len(res.steps),
            summary=res.summary,
            playbook_path=str(res.playbook_path) if res.playbook_path else None,
            report_path=str(res.report_path) if res.report_path else None,
        )
