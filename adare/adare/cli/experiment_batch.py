"""`adare experiment batch`: many runs in parallel through a queue."""

import json
import logging
import shlex
import sys
from datetime import datetime
from pathlib import Path

import click

from adare.cli.output import is_machine_output
from adare.cli.utils import get_project_path
from adare.exceptions import LoggedErrorException
from adare.helperfunctions.path_resolution import resolve_environment_path, resolve_experiment_path

log = logging.getLogger(__name__)

KEEP_SETTING = 'ADARE_TEST_RUNS_KEEP'


class OutdatedImageAgentError(LoggedErrorException):
    """The images of a batch do not contain the current guest agent."""


def _combinations(project_path: Path, names: tuple[str, ...], environment: str | None) -> dict[str, list[str]]:
    """Environment -> experiments. Without ``-e`` an experiment runs on the environments it lists."""
    from adare.backend.experiment.batch_runner import ExperimentEnvironmentMatcher
    from adare.database.api.experiment import ExperimentApi

    matcher = ExperimentEnvironmentMatcher(project_path)
    found: dict[str, set[str]] = {}
    for name in names:
        if environment:
            pairs = matcher.get_valid_combinations(name, resolve_environment_path(environment, project_path))
        else:
            experiments = matcher.match_experiments(name)
            if not experiments:
                raise LoggedErrorException(
                    log,
                    f'No experiment found matching "{name}"',
                    possible_solutions=['List the experiments with: adare experiment list'],
                )
            pairs = {}
            with ExperimentApi(project_path) as api:
                for experiment in experiments:
                    row = api.get_experiment_by_project_and_name(project_path, experiment)
                    listed = [env.name for env in row.environments if env is not None]
                    if not listed:
                        raise LoggedErrorException(
                            log,
                            f'Experiment "{experiment}" lists no environments',
                            possible_solutions=[
                                'Choose one with -e/--environment',
                                f'Add one with: adare experiment add-env {experiment} <environment>',
                            ],
                        )
                    for env_name in listed:
                        pairs.setdefault(env_name, []).append(experiment)
        for env_name, experiments in pairs.items():
            found.setdefault(env_name, set()).update(experiments)
    return {env_name: sorted(experiments) for env_name, experiments in sorted(found.items())}


def _load_experiments(project_path: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    """Load experiments given by name once, so that the parallel runs find them unchanged."""
    from adare.backend.experiment.batch_runner import ExperimentEnvironmentMatcher
    from adare.backend.experiment.commands import experiment_load

    matcher = ExperimentEnvironmentMatcher(project_path)
    resolved = []
    for name in names:
        experiment = name if matcher.has_glob_pattern(name) else resolve_experiment_path(name, project_path)
        for match in matcher.match_experiments(experiment) or [experiment]:
            if not matcher.has_glob_pattern(match):
                experiment_load(project_path, match, force=False, silent=True)
        resolved.append(experiment)
    return tuple(resolved)


def _agent_versions(project_path: Path) -> dict[str, str]:
    """Build the agent wheels once for all runs; the versions they carry."""
    from adare.backend.experiment.agent_wheels import ensure_vm_runtime, wheel_versions
    from adare.backend.project.directory import ProjectDirectory
    from adare.config.configdirectory import ADARELIB_DIR, ADAREVM_DIR

    runtime = ProjectDirectory(project_path).vm_runtime
    ensure_vm_runtime(runtime, {'adarevm': ADAREVM_DIR, 'adarelib': ADARELIB_DIR})
    return wheel_versions(runtime / 'wheels')


def _check_image_agents(environments: list[str], versions: dict[str, str], allowed: bool) -> None:
    """Stop, or ask, when runs would reinstall the agent every time."""
    from adare.backend.experiment.image_agent import outdated_environments

    outdated = outdated_environments(environments, versions)
    if not outdated:
        return
    names = ', '.join(outdated)
    message = f'The VM image of {names} does not contain the current guest agent: every run would install it again.'
    if allowed:
        click.echo(f'Warning: {message}', err=True)
        return
    if sys.stdin.isatty() and not is_machine_output():
        click.echo(message, err=True)
        if click.confirm('Start the batch anyway?', default=False, err=True):
            return
    raise OutdatedImageAgentError(
        log,
        message,
        possible_solutions=[
            'Rebuild the image with this ADARE version',
            'Or start anyway with --allow-outdated-agent',
        ],
    )


def _run_options(arguments) -> list[str]:
    """The options handed to every `adare experiment run`."""
    options = []
    if arguments.production:
        options.append('--production')
    if arguments.debug_screenshots:
        options.append('--debug-screenshots')
    if arguments.vm_memory:
        options += ['--vm-memory', str(arguments.vm_memory)]
    if arguments.vm_cpus:
        options += ['--vm-cpus', str(arguments.vm_cpus)]
    for text in arguments.run_option:
        options += shlex.split(text)
    # Report a wrong option now and not once per run
    arguments.run_command.make_context('run', ['experiment', *options])
    return options


def _kept_test_runs(runs_per_pair: int) -> dict[str, str]:
    """Let test mode keep every run of the batch (it removes all but the newest few otherwise)."""
    from adare.config import settings

    keep = settings.get_number(KEEP_SETTING)
    if keep < 0 or keep >= runs_per_pair:
        return {}
    click.echo(
        f'Note: the test runs of this batch are kept, but the next single test run removes all but the newest '
        f'{keep:g} again. Use --production, or raise {KEEP_SETTING} (adare system settings).',
        err=True,
    )
    return {KEEP_SETTING: str(runs_per_pair)}


def exec_experiment_batch(arguments):
    """Plan the runs, check what can be checked once, then work through the queue."""
    from adare.backend.experiment.batch_queue import (
        BatchQueue,
        HostRoom,
        ProcessLauncher,
        forwarded_signals,
        plan_jobs,
        summary_dict,
    )

    project_path = get_project_path(arguments)
    run_options = _run_options(arguments)
    names = _load_experiments(project_path, arguments.experiments)
    combinations = _combinations(project_path, names, arguments.environment)
    jobs = plan_jobs(combinations, arguments.repeat)
    machine = is_machine_output()

    def report(line: str) -> None:
        click.echo(f'{datetime.now():%H:%M:%S}  {line}', err=machine)

    if arguments.dry_run:
        plan = [{'experiment': j.experiment, 'environment': j.environment, 'repeat': j.repeat} for j in jobs]
        click.echo(json.dumps(plan, indent=2) if machine else '\n'.join(str(job) for job in jobs))
        return

    _check_image_agents(list(combinations), _agent_versions(project_path), arguments.allow_outdated_agent)
    extra_env = {} if arguments.production else _kept_test_runs(arguments.repeat * (1 + arguments.retries))

    output_dir = project_path / '.adare' / 'batches' / f'{datetime.now():%Y-%m-%d_%H-%M-%S}'
    output_dir.mkdir(parents=True)
    parallel = None if arguments.parallel == 'auto' else int(arguments.parallel)
    queue = BatchQueue(
        jobs,
        ProcessLauncher(project_path, run_options, extra_env),
        project_path,
        output_dir,
        parallel=parallel,
        retries=arguments.retries,
        room=None if parallel else HostRoom.for_environments(combinations),
        report=report,
    )
    at_once = f'at most {parallel}' if parallel else 'as many as the host has room for'
    report(f'{len(jobs)} runs, {at_once} at a time; output in {output_dir}')
    with forwarded_signals(queue):
        summary = queue.run()

    data = summary_dict(queue, summary, output_dir)
    (output_dir / 'summary.json').write_text(json.dumps(data, indent=2) + '\n')
    if machine:
        from adare.cli.output import get_formatter_from_context

        formatter, output_file, dual_output = get_formatter_from_context()
        formatter.print_or_save(data, output_file, dual_output)
    else:
        summary.print_summary()
        if queue.repeated:
            click.echo(f'{len(queue.repeated)} failed start(s) were repeated; those runs stay listed as failed.')
        click.echo(f'Most at once: {queue.peak}. Result: {output_dir / "summary.json"}')
    sys.exit(summary.exit_code)


def _parallel(_ctx, _param, value: str) -> str:
    if value != 'auto' and not (value.isdigit() and int(value) > 0):
        raise click.BadParameter('must be "auto" or a number above 0')
    return value


def register(experiment_group, exec_with_error_printing):
    """Add ``batch`` to the experiment group (``run`` must be registered already)."""
    from types import SimpleNamespace

    from adare.cli.output import output_options

    @experiment_group.command()
    @output_options
    @click.argument('experiments', nargs=-1, required=True)
    @click.option('-e', '--environment', help='Environment name or pattern (default: those each experiment lists)')
    @click.option('--repeat', '-n', type=click.IntRange(min=1), default=1, show_default=True, help='Runs of each')
    @click.option(
        '--parallel',
        '-j',
        default='auto',
        show_default=True,
        callback=_parallel,
        help='Runs at a time: a number, or auto for as many as CPU, RAM and disk have room for',
    )
    @click.option(
        '--retries',
        type=click.IntRange(min=0),
        default=1,
        show_default=True,
        help='How often a run is repeated that failed before its playbook started',
    )
    @click.option('--production', '--prod', is_flag=True, help='Production runs instead of test runs')
    @click.option('--debug-screenshots', is_flag=True, help='Save screenshots of every run')
    @click.option('--vm-memory', type=int, help='VM RAM in MB')
    @click.option('--vm-cpus', type=int, help='VM CPU count')
    @click.option(
        '--run-option',
        multiple=True,
        help='Any other option of "adare experiment run", e.g. --run-option "--capture-pcap" (repeatable)',
    )
    @click.option('--allow-outdated-agent', is_flag=True, help='Start although runs must install the agent each time')
    @click.option('--dry-run', is_flag=True, help='Only list the runs')
    @click.option('--project', '-p', help='Name of the project')
    def batch(**options):
        """Run many experiments in parallel through a queue.

        \b
        EXPERIMENTS are names or patterns (quote them):
          adare experiment batch my_experiment --repeat 20
          adare experiment batch 'browser_*' other -e ubuntu-2404 -j 4

        Runs start when the host has room for them. A run that failed before its playbook
        started is repeated; a run whose playbook started never is. No further runs start
        when the disk is nearly full. Ctrl-C lets the running ones wind down.

        Exit code: 0 all passed, 1 any run did not pass, 130 interrupted.
        """
        arguments = SimpleNamespace(**options, run_command=experiment_group.commands['run'])
        exec_with_error_printing(exec_experiment_batch, arguments)
