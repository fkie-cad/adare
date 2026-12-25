# external imports
import logging
from pathlib import Path

import adare.backend.experiment.database as experiment_database

# internal imports
from adare.backend.experiment.commands.validate import __validate_testset_compatibility
from adare.backend.experiment.directory import ExperimentDirectory
from adare.backend.experiment.exceptions import (
    ExperimentAlreadyExistsError,
    ExperimentDirectoryDoesNotExistError,
    ExperimentIntegrityError,
    ExperimentNotChanged,
)
from adare.backend.project.directory import ProjectDirectory
from adare.exceptions import NotLoggedInError
from adare.webappaccess.download import download_experiment, sync
from adare.webappaccess.login import is_logged_in

log = logging.getLogger(__name__)


def experiment_sync(project_path: Path, experiment_ulid: str):
    if not is_logged_in():
        log.info('sync is not possible because user is not logged in')
        return
    # get experiment from database
    sha256 = experiment_database.get_experiment_hash(project_path, experiment_ulid)
    # download experiment from webapp
    metadata_remote = sync(sha256, 'experiment')
    if not metadata_remote:
        log.info(f'experiment {experiment_ulid} does not exist remotely')
        return
    is_published = metadata_remote.get('published')
    remote_url = metadata_remote.get('gitea_url')
    remote_ulid = metadata_remote.get('ulid')
    abstract_tests_ulids = metadata_remote.get('abstract_tests_ulids')
    experiment_database.sync_experiment(
        project_path, experiment_ulid, remote_ulid, abstract_tests_ulids, remote_url, is_published
    )
    log.info(f'experiment {experiment_ulid} synced')


class ExperimentHasProductionRunsError(ExperimentIntegrityError):
    """A changed experiment cannot be reloaded: it has production runs made with the loaded version."""


def production_runs_conflict(experiment_name: str, production_runs: int) -> ExperimentHasProductionRunsError:
    """The error for reloading (or re-ingesting) a changed experiment that has production runs."""
    return ExperimentHasProductionRunsError(
        log,
        f'experiment [i]{experiment_name}[/i] has changed since it was loaded, and its '
        f'{production_runs} production run(s) were made with the loaded version. Reloading it '
        f'would put them under a playbook they did not run, so nothing was changed.',
        possible_solutions=[
            f'Run the changed playbook as a new experiment: adare experiment clone {experiment_name} '
            f'<new-name>, then restore experiments/{experiment_name}/playbook.yml to the loaded version',
            f'Restore experiments/{experiment_name}/playbook.yml to the loaded version to keep running it',
            f'Replace the experiment and delete all {production_runs} production run(s): '
            f'adare experiment load {experiment_name} --force',
        ],
    )


def __experiment_update(project_path: Path, experiment_ulid, experiment_name, experiment_directory, force):
    from adare.database.api.experiment import ExperimentApi

    # Detect environment changes before updating
    env_changes_detected = False
    added_envs = []
    removed_envs = []

    try:
        with ExperimentApi(project_path) as api:
            # Get current environments from database
            old_env_names = api.get_experiment_environment_names(experiment_ulid)

            # Get new environments from metadata.yml
            new_metadata = experiment_directory.load_metadata()
            new_env_names = new_metadata.environments

            # Calculate diff
            old_set = set(old_env_names)
            new_set = set(new_env_names)
            added_envs = list(new_set - old_set)
            removed_envs = list(old_set - new_set)

            if added_envs or removed_envs:
                env_changes_detected = True
                log.info(f'Detected environment changes for experiment {experiment_name}')
                if added_envs:
                    log.info(f'  + Added: {", ".join(added_envs)}')
                if removed_envs:
                    log.info(f'  - Removed: {", ".join(removed_envs)}')
    except (ValueError, KeyError, OSError) as e:
        log.warning(f'Failed to detect environment changes: {e}')

    # This must run unconditionally, --force included. --force exists to authorise
    # overwriting runs when the *content* actually changed (see the num_runs check
    # below); it was never meant to bypass "did anything change at all". Previously
    # `not force and ...` short-circuited this whole check whenever --force was given,
    # so a byte-identical reload (e.g. re-running `load -f` after a run, with no edits
    # in between) fell straight through to the then-unconditional remove_experiment() below
    # -- which cascades and deletes every run of that experiment -- followed by
    # create_experiment(), minting a brand-new ULID for identical content and orphaning
    # the prior run(s). Redundant reloads must stay a no-op (ExperimentNotChanged),
    # regardless of --force.
    if not experiment_database.check_for_experiment_change(project_path, experiment_ulid, experiment_directory.sha256):
        raise ExperimentNotChanged(log, f'experiment [i]{experiment_ulid}[/i] has not changed')
    log.info(f'experiment {experiment_ulid} has changed')
    num_runs = experiment_database.get_experiment_run_count(project_path, experiment_ulid, exclude_fake=True)
    if num_runs == 0:
        # Nothing to lose: refresh the row in place (same id); only finished fake runs go.
        experiment_database.reload_experiment_in_place(project_path, experiment_ulid, experiment_directory)
        ulid = experiment_ulid
        log.info(f'experiment {experiment_ulid} reloaded in place')
    elif not force:
        # Production runs record neither the playbook hash nor the YAML they ran, so an
        # in-place reload would put them under a playbook they never executed (and make
        # the next `run --production` see no change). Refuse, never delete them.
        raise production_runs_conflict(experiment_name, num_runs)
    else:
        # Only the explicit `adare experiment load --force`: replace the experiment,
        # deleting all of its runs, production runs included (documented behaviour).
        experiment_database.remove_experiment(project_path, experiment_ulid)
        log.info(f'experiment {experiment_ulid} removed with its {num_runs} production run(s) (--force)')
        ulid = experiment_database.create_experiment(name=experiment_name, experiment_directory=experiment_directory)
        log.info(f'experiment {experiment_name} created as {ulid}')

    # Log user-friendly message about environment changes
    if env_changes_detected:
        log.info(f'Experiment {experiment_name} (ulid: {ulid}) was loaded successfully')
        if added_envs or removed_envs:
            log.info('  Environment changes detected:')
            if added_envs:
                log.info(f'    + Added: {", ".join(added_envs)}')
            if removed_envs:
                log.info(f'    - Removed: {", ".join(removed_envs)}')
    else:
        log.info(f'Experiment {experiment_name} (ulid: {ulid}) was loaded successfully')

    return ulid


def experiment_load(project_path: Path, experiment_name: str, force: bool = False, silent: bool = False):
    """Load an experiment's files into the project database, or reload a loaded one.

    A reload whose playbook hash is unchanged is a no-op. A changed experiment
    without production runs is refreshed in place (same row and id) after its
    finished fake runs are deleted. A changed experiment with production runs is refused
    (:class:`ExperimentHasProductionRunsError`); only ``force`` -- reserved for the
    explicit ``adare experiment load --force`` -- replaces it, deleting all its runs.
    """
    from adare.console import print_success_message

    # todo: fix bug that we can have two identical experiments
    experiment_directory = ExperimentDirectory(project_path, experiment_name)
    if not experiment_directory.exists():
        raise ExperimentDirectoryDoesNotExistError(
            log,
            f'experiment directory [b]{experiment_directory.path}[/b] does not exist',
            possible_solutions=[
                f'copy the experiment directory to [b]{experiment_directory.path.parent}[/b]',
                'create the experiment directory with `adare experiment create`',
            ],
        )
    experiment_directory.check_for_missing_files()

    # Validate testset compatibility with available testfunctions
    __validate_testset_compatibility(experiment_directory)

    was_updated = False
    if experiment_ulid := experiment_database.get_experiment_by_project_and_name(
        project_path, experiment_name, trigger_error=False
    ):
        try:
            experiment_ulid = __experiment_update(
                project_path, experiment_ulid, experiment_name, experiment_directory, force
            )
            was_updated = True
        except ExperimentNotChanged:
            experiment_sync(project_path, experiment_ulid)
    else:
        # Create experiment atomically (playbook population is now part of the transaction)
        experiment_ulid = experiment_database.create_experiment(
            name=experiment_name, experiment_directory=experiment_directory, project_path=project_path
        )
        log.info(f'experiment {experiment_name} created')

    experiment_sync(project_path, experiment_ulid)

    # Protect experiment files after loading
    from adare.helperfunctions.integrity import protect_loaded_files

    experiment_files = [experiment_directory.playbookfile]
    if experiment_directory.metadatafile.exists():
        experiment_files.append(experiment_directory.metadatafile)
    protected_files = protect_loaded_files(experiment_files)
    log.info(f'Protected {len(protected_files)} experiment files')

    # Provide clear user feedback only if not in silent mode
    if not silent:
        action = "updated" if was_updated else "loaded"
        next_steps = [
            f'Run the experiment with: adare experiment run {experiment_name} -e <environment>',
        ]

        print_success_message(
            title=f'Experiment "{experiment_name}" {action} successfully!',
            location=str(experiment_directory.path),
            next_steps=next_steps,
            tip=f'show the experiment info with `adare experiment info {experiment_name}` to see the details',
        )


def experiment_download(project: Path, experiment_ulid: str):
    if not is_logged_in():
        raise NotLoggedInError(log)
    # check if experiment exists in database
    if experiment_database.get_experiment_by_ulid(project, experiment_ulid):
        raise ExperimentAlreadyExistsError(
            log,
            f'experiment {experiment_ulid} already exists',
        )

    # download experiment from webapp
    project = ProjectDirectory(project)
    experiment_name = download_experiment(experiment_ulid, project.experiments)
    log.info(f'experiment {experiment_ulid} downloaded')
    log.info(f'experiment {experiment_name} ({experiment_ulid}) downloaded successfully')
