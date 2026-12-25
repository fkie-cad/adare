# external imports
# configure logging
import logging
from datetime import UTC, datetime
from pathlib import Path
from weakref import WeakSet

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from adare.backend.experiment.directory import ExperimentDirectory

# internal imports
from adare.config.configdirectory import PROG_PARSEANDTEST_DIR
from adare.database.api.base import ProjectDatabaseApi
from adare.database.api.project import ProjectDbApi
from adare.database.api.run_cleanup import delete_runs
from adare.database.exceptions import EnvironmentMissingError
from adare.database.fixtures import fixture_stages, fixture_status
from adare.database.models.global_models import Tag, TestFunction, TestFunctionFile
from adare.database.models.project_models import (
    AbstractTest,
    Experiment,
    ExperimentRun,
    ExperimentRunFiles,
    LogFile,
    RunArtifact,
    SyncMetadata,
    TestParameterEntry,
    mapping_experiment_abstracttest,
)
from adare.database.models.sync_identity import apply_remote_identity
from adare.exceptions import TestSetFormatError
from adarelib.constants import StatusEnum
from adarelib.testset.type import Test as FTest
from adarelib.testset.type import TestsetFile as FTestsetFile

log = logging.getLogger(__name__)

# Databases that have their statuses and stages: checking them takes about 90 queries, and the
# event writer opens an ExperimentApi per event. Keyed by engine, because a database file that is
# deleted and recreated gets a new one (see ``_engine_for``).
_SEEDED_ENGINES: WeakSet[Engine] = WeakSet()


class ExperimentApi(ProjectDatabaseApi):
    testfunction_locations: dict[str, Path] = {
        'default': PROG_PARSEANDTEST_DIR / 'src' / 'parseandtest' / 'testfunctions',
    }

    def __init__(self, project_path: Path):
        super().__init__(project_path)

    def __enter__(self):
        super().__enter__()
        if self._engine not in _SEEDED_ENGINES:
            self.__fixtures()
            _SEEDED_ENGINES.add(self._engine)
        return self

    def __fixtures(self):
        fixture_status(self._session)
        fixture_stages(self._session)

    def __exit__(self, exc_type, exc_val, exc_tb):
        super().__exit__(exc_type, exc_val, exc_tb)

    def get_project_by_path(self, project_path: Path):
        """
        Get project by path using the global database API.
        """
        with ProjectDbApi() as project_api:
            return project_api.get_project_by_path(project_path)

    def delete_experiment_run(self, experiment_run: ExperimentRun) -> list[str]:
        """
        Deletes the experiment run and every row it owns (see :func:`delete_runs`).

        Returns:
            The run's directory path (empty if it never got one), for removing it from disk.
        """
        return delete_runs(self._session, [experiment_run])

    def get_experiment_by_project_and_name(self, project_path: Path, experiment_name: str) -> Experiment:
        # In the new architecture, experiments are stored per-project
        # We simply query the experiment by name in the current project database
        experiment = self._session.query(Experiment).filter_by(name=experiment_name).first()

        if not experiment:
            return None

        return experiment

    def get_or_create_tags(self, tags: list[str]) -> list:
        """
        Returns the tag objects for the given tag names.
        """
        tag_objects = []
        for tag in tags:
            tag_obj = self._session.query(Tag).filter_by(name=tag).first()
            if not tag_obj:
                tag_obj = Tag(name=tag)
                self._session.add(tag_obj)
            tag_objects.append(tag_obj)
        return tag_objects

    def get_environments_by_name(self, names: list[str]) -> list:
        """
        Get environment IDs for the given environment names from the global database.
        Returns environment IDs that can be stored in experiment.environment_ids
        """
        from adare.database.api.base import GlobalDatabaseApi
        from adare.database.models.global_models import Environment

        environment_ids = []
        try:
            with GlobalDatabaseApi() as global_api:
                # Fix N+1 query: Use single query with IN clause
                environments = (
                    global_api._session.query(Environment)
                    .filter(Environment.name.in_(names), Environment.is_current)
                    .all()
                )

                # Preserve order from input names
                env_map = {env.name: env.id for env in environments}
                environment_ids = [env_map[name] for name in names if name in env_map]
        except SQLAlchemyError as e:
            log.error(f"Database error querying global environments: {e}")

        return environment_ids

    def get_environment(self, environment_name: str, project_name: str = None):
        """
        Get environment by name from the global database.
        project_name is ignored since environments are now global.
        The environment is returned detached, with its ``vm`` already loaded.
        """
        from sqlalchemy.orm import joinedload

        from adare.database.api.base import GlobalDatabaseApi
        from adare.database.models.global_models import Environment

        try:
            with GlobalDatabaseApi() as global_api:
                return (
                    global_api._session.query(Environment)
                    .options(joinedload(Environment.vm))
                    .filter(Environment.name == environment_name, Environment.is_current)
                    .first()
                )
        except SQLAlchemyError as e:
            log.error(f"Database error querying global environment '{environment_name}': {e}")
            return None

    def create_experiment(
        self, name: str, experiment_directory: ExperimentDirectory, auto_commit: bool = True
    ) -> Experiment:
        testset = experiment_directory.load_testset()
        metadata = experiment_directory.load_metadata()

        abstract_tests = self.__tests_from_testset(testset)
        environment_ids = self.get_environments_by_name(metadata.environments)
        if not environment_ids:
            log.info(
                'no environments found for experiment - environments can be added later with: adare experiment add-env'
            )

        experiment = Experiment(
            name=name,
            description=metadata.description,
            sha256=experiment_directory.sha256,
            sha256_playbook=experiment_directory.sha256_playbook,
            sha256_metadata=experiment_directory.sha256_metadata,
            environment_ids=environment_ids,
        )
        experiment.abstract_tests = abstract_tests
        self._session.add(experiment)

        # Flush to get ULID assigned without committing
        self._session.flush()

        # Handle tags from metadata
        for tag in self.__project_tags(metadata.tags or []):
            if tag not in experiment.tags:
                experiment.tags.append(tag)

        # Populate playbook models from YAML file
        self.__populate_playbook(experiment, experiment_directory)

        if auto_commit:
            self._session.commit()

        log.debug(f'added experiment {experiment.id} to database')
        return experiment

    def __project_tags(self, tag_names: list[str]) -> list:
        """The project tags of ``tag_names`` (stripped, lower-cased), created if missing."""
        from adare.database.models.project_models import Tag as ProjectTag

        tags: list = []
        for tag_name in tag_names:
            name = tag_name.strip().lower()
            tag = self._session.query(ProjectTag).filter(ProjectTag.name == name).first()
            if not tag:
                tag = ProjectTag(name=name)
                self._session.add(tag)
            if tag not in tags:
                tags.append(tag)
        return tags

    def __populate_playbook(self, experiment: Experiment, experiment_directory: ExperimentDirectory):
        """(Re-)ingest the experiment's playbook.yml in this session (commits); None without the file."""
        if not experiment_directory.playbookfile.exists():
            return None
        from adare.database.api.playbook import PlaybookApi

        # Create a PlaybookApi that reuses our existing session
        playbook_api = PlaybookApi(self.project_path)
        playbook_api._session = self._session  # Reuse the current session
        playbook_api._engine = self._engine  # Reuse the current engine

        try:
            playbook = playbook_api.populate_playbook_from_file(
                experiment, experiment_directory.playbookfile, parsed_playbook=experiment_directory._cached_playbook
            )
        except (SQLAlchemyError, OSError) as e:
            log.error(f'failed to populate playbook models for experiment {experiment.id}: {e}')
            raise
        log.debug(f'populated playbook models for experiment {experiment.id}')
        return playbook

    def refresh_experiment(
        self, experiment: Experiment, experiment_directory: ExperimentDirectory, include_metadata: bool = True
    ):
        """Bring a loaded experiment in line with its changed files, in place, and commit.

        The row (and its id) and its runs stay. Refreshed is what :meth:`create_experiment`
        derives from the files: the hashes, the tests and the playbook (re-ingested:
        version bump, items that executions reference are kept as superseded, see
        ``PlaybookApi.populate_playbook_from_file``) and, with ``include_metadata``,
        description, environments, tags and the metadata hash.

        The server identity (set by ``experiment_sync``) belongs to the old content hash
        and is dropped when the hash changes; the next sync looks the new hash up.

        Returns:
            The re-ingested ``Playbook`` (None when the experiment has no playbook file).
        """
        testset = experiment_directory.load_testset()
        experiment.abstract_tests = self.__tests_from_testset(testset, experiment)
        # The columns a load sets (as create_experiment does); setattr because the
        # legacy Column-typed model gives mypy Column[...] for these attributes.
        columns: dict = {
            'sha256': experiment_directory.sha256,
            'sha256_playbook': experiment_directory.sha256_playbook,
        }
        if include_metadata:
            metadata = experiment_directory.load_metadata()
            experiment.tags = self.__project_tags(metadata.tags or [])
            columns.update(
                description=metadata.description,
                environment_ids=self.get_environments_by_name(metadata.environments),
                sha256_metadata=experiment_directory.sha256_metadata,
            )
        if experiment.sha256 != experiment_directory.sha256 and experiment.sync_metadata is not None:
            stale_identity = experiment.sync_metadata
            experiment.sync_metadata = None
            self._session.delete(stale_identity)
        for column, value in columns.items():
            setattr(experiment, column, value)
        self._session.flush()

        playbook = self.__populate_playbook(experiment, experiment_directory)
        self._session.commit()
        log.debug(f'refreshed experiment {experiment.id} in place')
        return playbook

    def get_experiment(self, name: str, environment_id: str) -> Experiment:
        """Get experiment by name that uses the specified environment ID."""
        experiment = self._session.query(Experiment).filter(Experiment.name == name).first()
        if experiment and experiment.environment_ids and environment_id in experiment.environment_ids:
            return experiment
        return None

    def get_experiment_by_ulid(self, experiment_ulid: str) -> Experiment:
        return self._session.query(Experiment).filter(Experiment.id == experiment_ulid).first()

    def get_experiment_environment_names(self, experiment_ulid: str) -> list[str]:
        """Get current environment names from experiment's environment_ids."""
        from adare.database.api.base import GlobalDatabaseApi
        from adare.database.models.global_models import Environment

        experiment = self.get_experiment_by_ulid(experiment_ulid)
        if not experiment or not experiment.environment_ids:
            return []

        environment_names = []
        try:
            with GlobalDatabaseApi() as global_api:
                # Fix N+1 query: Use single query with IN clause instead of loop
                environments = (
                    global_api._session.query(Environment).filter(Environment.id.in_(experiment.environment_ids)).all()
                )

                # Preserve original order from environment_ids
                env_map = {env.id: env.name for env in environments}
                environment_names = [env_map[env_id] for env_id in experiment.environment_ids if env_id in env_map]
        except SQLAlchemyError as e:
            log.error(f"Database error querying environment names for experiment {experiment_ulid}: {e}")

        return environment_names

    @staticmethod
    def _environment_names_by_id(environment_ids: list[str]) -> dict[str, str]:
        """Map environment ids (any version) to their names; unknown ids are left out."""
        from adare.database.api.base import GlobalDatabaseApi
        from adare.database.models.global_models import Environment

        with GlobalDatabaseApi() as global_api:
            rows = (
                global_api._session.query(Environment.id, Environment.name)
                .filter(Environment.id.in_(environment_ids))
                .all()
            )
        return {env_id: name for env_id, name in rows}

    def update_experiment_environments(self, experiment_ulid: str, new_env_names: list[str], auto_commit: bool = True):
        """Update experiment's environment_ids based on new environment names."""
        experiment = self.get_experiment_by_ulid(experiment_ulid)
        if not experiment:
            raise ValueError(f"Experiment {experiment_ulid} not found")

        # Get new environment IDs from names
        new_environment_ids = self.get_environments_by_name(new_env_names)
        if not new_environment_ids and new_env_names:
            raise EnvironmentMissingError(
                log,
                message=f'Environments not found: {new_env_names}',
                possible_solutions=[
                    'Load the environment with [i]adare environment load[/i]',
                    'Create a new environment with [i]adare environment create[/i]',
                ],
            )

        # Update environment_ids
        experiment.environment_ids = new_environment_ids

        if auto_commit:
            self._session.commit()

        log.debug(f"Updated experiment {experiment_ulid} environments to: {new_env_names}")

    def add_experiment_environment(self, experiment_ulid: str, environment_id: str, auto_commit: bool = True) -> bool:
        """Register an environment id into the experiment's indicator list.

        ``environment_ids`` is a *discovery indicator* of where an experiment can
        run, not a hard gate. It holds one id per environment *name*: versions of
        the same name (``env load --force``) replace each other, keeping the newest,
        so a reload never turns one environment into "multiple environments".
        Returns ``True`` when a change was made, ``False`` otherwise.
        """
        experiment = self.get_experiment_by_ulid(experiment_ulid)
        if not experiment:
            raise ValueError(f"Experiment {experiment_ulid} not found")

        current_ids = list(experiment.environment_ids or [])
        names = self._environment_names_by_id([*current_ids, environment_id])
        name = names.get(environment_id)
        same_name = [env_id for env_id in current_ids if name is not None and names.get(env_id) == name]
        # ULIDs sort by creation time: the newest version wins.
        keep = max([*same_name, environment_id])
        new_ids: list[str] = []
        for env_id in current_ids:
            if env_id in same_name:
                if keep not in new_ids:
                    new_ids.append(keep)
            elif env_id not in new_ids:
                new_ids.append(env_id)
        if keep not in new_ids:
            new_ids.append(keep)
        if new_ids == current_ids:
            return False

        # Reassign a new list so SQLAlchemy detects the change on the JSON column
        experiment.environment_ids = new_ids

        if auto_commit:
            self._session.commit()

        log.debug(f"Registered environment {environment_id} into experiment {experiment_ulid}")
        return True

    def update_experiment_metadata_hash(
        self, experiment_ulid: str, sha256_metadata: str, auto_commit: bool = True
    ) -> None:
        """Refresh the stored metadata hash after metadata.yml was rewritten (bookkeeping)."""
        experiment = self.get_experiment_by_ulid(experiment_ulid)
        if experiment:
            experiment.sha256_metadata = sha256_metadata
            if auto_commit:
                self._session.commit()

    def get_unlinked_runs(self) -> list[ExperimentRun]:
        """Return experiment runs that are not linked to any experiment (experiment_id IS NULL)."""
        return self._session.query(ExperimentRun).filter(ExperimentRun.experiment_id.is_(None)).all()

    def link_run_to_experiment(self, run_ulid: str, experiment_ulid: str, auto_commit: bool = True) -> None:
        """Attach an existing run to an experiment by ulid."""
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == run_ulid).first()
        if experiment_run:
            experiment_run.experiment_id = experiment_ulid
            if auto_commit:
                self._session.commit()

    def __create_logfile(self, path: Path) -> LogFile:
        logfile = LogFile(name=path.name, path=path.as_posix())
        self._session.add(logfile)
        return logfile

    def update_experiment_run(
        self, run_ulid: str, path: Path, logfile_adare: Path, logfile_adarevm: Path, status: int
    ) -> ExperimentRun:
        """
        Update experiment run with VM-specific data (path, logfiles, status).
        The experiment and environment should already be set via set_experiment_run_base_info().
        """
        experiment_run_files = ExperimentRunFiles(
            log_adare=self.__create_logfile(logfile_adare),
            log_adarevm=self.__create_logfile(logfile_adarevm),
        )
        self._session.add(experiment_run_files)
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == run_ulid).first()
        experiment_run.path = path.as_posix()
        experiment_run.files = experiment_run_files
        experiment_run.status = status
        self._session.commit()
        return experiment_run

    def initialize_experiment_run(self, fake: bool = False, id: str = None) -> ExperimentRun:
        experiment_run = ExperimentRun(id=id, fake=fake) if id else ExperimentRun(fake=fake)
        self._session.add(experiment_run)
        self._session.commit()
        return experiment_run

    def set_experiment_run_base_info(
        self, run_ulid: str, experiment: Experiment, environment_id: str, vm_hash: str | None = None
    ) -> ExperimentRun:
        """
        Set the basic experiment and environment information early in the process.
        This prevents orphaned experiment runs if the process is interrupted early.
        """
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == run_ulid).first()
        if experiment_run:
            experiment_run.experiment = experiment
            experiment_run.environment_id = environment_id
            experiment_run.vm_hash = vm_hash
            self._session.commit()
        return experiment_run

    def add_run_artifact(
        self,
        run_ulid: str,
        kind: str,
        path: str,
        machine_name: str | None = None,
        format: str | None = None,  # noqa: A002
    ) -> RunArtifact | None:
        """Record a per-machine artifact (disk image, pcap, ...) produced by a run.

        ``machine_name`` is None for today's single-VM runs; multi-machine runs
        will populate it per :class:`RunArtifact`.
        """
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == run_ulid).first()
        if not experiment_run:
            log.warning(f"Cannot record artifact '{kind}' - experiment run {run_ulid} not found")
            return None

        artifact = RunArtifact(
            experiment_run_id=experiment_run.id,
            machine_name=machine_name,
            kind=kind,
            format=format,
            path=path,
        )
        self._session.add(artifact)
        self._session.commit()
        return artifact

    def update_experiment_run_start(self, experiment_run_ulid: str, timestamp: datetime):
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == experiment_run_ulid).first()
        if experiment_run:
            experiment_run.start_time = timestamp
            self._session.commit()

    def update_experiment_run_end(self, experiment_run_ulid: str, timestamp: datetime):
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == experiment_run_ulid).first()
        if experiment_run:
            experiment_run.end_time = timestamp
            self._session.commit()

    def remove_experiment_by_ulid(self, experiment_ulid: str) -> list[str]:
        """Remove the experiment and its runs; return the deleted runs' directory paths."""
        if experiment := self._session.query(Experiment).filter(Experiment.id == experiment_ulid).first():
            return self.remove_experiment(experiment)
        raise ValueError(f'experiment with ulid {experiment_ulid} not found')

    def remove_experiment(self, experiment: Experiment) -> list[str]:
        """Remove the experiment and all its runs; return the deleted runs' directory paths."""
        paths = delete_runs(self._session, list(experiment.runs))
        # The runs are gone; reload the collection so the experiment's delete cascade
        # does not visit them a second time.
        self._session.expire(experiment, ['runs'])
        self._session.delete(experiment)
        return paths

    def remove_fake_experiment_run(self, experiment_run_ulid: str) -> list[str]:
        """Remove a fake run; return its directory path (empty if not found or it has none)."""
        experiment_run = (
            self._session.query(ExperimentRun)
            .filter(ExperimentRun.id == experiment_run_ulid, ExperimentRun.fake)
            .first()
        )
        if experiment_run:
            # Query already filtered for fake == True, so if it exists, it's guaranteed to be fake
            return delete_runs(self._session, [experiment_run])
        # Experiment run not found or not fake - log and continue (may have been already deleted)
        log.debug(f'Fake experiment run with ulid {experiment_run_ulid} not found (may have been already deleted)')
        return []

    def experiment_sha256_equals(self, experiment_ulid: str, sha256: str) -> bool:
        experiment = self._session.query(Experiment).filter(Experiment.id == experiment_ulid).first()
        return experiment.sha256 == sha256 if experiment else False

    @staticmethod
    def __resolve_test(test: FTest) -> tuple[str, dict, list[tuple[str, str]]]:
        """Look a test of a testset up in the global database.

        Returns the id of its testfunction, the version pins of that function and the
        test's parameters as ``(global parameter id, value)``.
        """
        from adare.database.api.base import GlobalDatabaseApi

        # Parse the test function name
        if '.' in test.function:
            testfunction_set, testfunction_type = test.function.split('.', maxsplit=1)
        else:
            testfunction_set = 'standard'
            testfunction_type = test.function

        # Look up the global test function
        testfunction_id = None
        # Reproducibility pin captured from the current (is_current) global rows.
        pin: dict = {}

        with GlobalDatabaseApi() as global_api:
            current = (
                global_api._session.query(TestFunction, TestFunctionFile)
                .join(TestFunctionFile, TestFunction.file_id == TestFunctionFile.id)
                .filter(TestFunction.is_current.is_(True))
            )
            in_set = current.filter(TestFunctionFile.name == testfunction_set)
            # Same order as get_testclass_from_testfunction: a name may carry its prefix itself (visual.exists)
            found = (
                in_set.filter(TestFunction.name == testfunction_type).first()
                or in_set.filter(TestFunction.name == test.function).first()
                or ('.' in test.function and current.filter(TestFunction.name == test.function).first())
            )
            if found:
                testfunction, testfunction_file = found
                testfunction_id = testfunction.id
                pin = {
                    'testfunction_file_name': testfunction_file.name,
                    'testfunction_file_version': testfunction_file.version,
                    'testfunction_file_sha256': testfunction_file.sha256hash,
                    'testfunction_version': testfunction.version,
                    'testfunction_sha256': testfunction.sha256hash,
                }

        if not testfunction_id:
            raise TestSetFormatError(
                log,
                message=f'testfunction [b]{test.function}[/b] mentioned in test [b]{test.name}[/b] does not exist in the database.',
                possible_solutions=[
                    f'check the name with: [i]adare test info {test.function}[/i] (a bare name means standard.<name>)',
                    'install the bundled testfunctions with: [i]adare test sync[/i]',
                ],
            )

        # Single query for all parameters of the test
        parameter_names = list(test.parameter.keys())

        with GlobalDatabaseApi() as global_api:
            from adare.database.models.global_models import TestParameter

            # Single query for all parameters
            global_parameters = (
                global_api._session.query(TestParameter).filter(TestParameter.name.in_(parameter_names)).all()
            )

            # Create lookup map
            param_map = {p.name: p.id for p in global_parameters}

            # Validate all parameters exist
            missing_params = set(parameter_names) - set(param_map.keys())
            if missing_params:
                raise TestSetFormatError(
                    log,
                    message=f'Test parameters {missing_params} used in test [b]{test.name}[/b] do not exist in the global database.',
                    possible_solutions=[
                        'Ensure parameter names are correct',
                        f'Check available parameters with: adare testfunction info {test.function}',
                    ],
                )

        return testfunction_id, pin, [(param_map[name], str(value)) for name, value in test.parameter.items()]

    def __tests_from_testset(self, testset: FTestsetFile, experiment: Experiment | None = None) -> list[AbstractTest]:
        """The test rows for the testset of an experiment that is loaded, or reloaded (``experiment``).

        A row belongs to one experiment and, once written, is never changed: finished runs
        show their parameters and version pins through it. A reload therefore keeps a row
        only if nothing about it would change, and gives the test a new row otherwise. The
        old row stays for the runs made with it; their verdict matches tests by name and
        testfunction, not by row (:func:`~adare.database.models.run_verdict.test_key`).
        """
        wanted: dict[tuple[str, str], tuple[dict, list[tuple[str, str]]]] = {}
        for test in testset.tests:
            testfunction_id, pin, parameters = self.__resolve_test(test)
            # The same test twice in one testset is one row with the parameters of both
            wanted.setdefault((test.name, testfunction_id), (pin, []))[1].extend(parameters)

        own_rows = {(str(row.name), str(row.testfunction_id)): row for row in self.__own_tests(experiment)}
        rows = []
        for (name, testfunction_id), (pin, parameters) in wanted.items():
            row = own_rows.get((name, testfunction_id))
            if row is None or not self.__describes(row, pin, parameters):
                row = AbstractTest(name=name, testfunction_id=testfunction_id, **pin)
                row.parameters = [TestParameterEntry(parameter_id=key, value=value) for key, value in parameters]
                self._session.add(row)
            rows.append(row)
        return rows

    def __own_tests(self, experiment: Experiment | None) -> list[AbstractTest]:
        """The tests of ``experiment`` that no other experiment uses.

        Databases from before tests were kept apart hold rows that several experiments share.
        """
        if experiment is None:
            return []
        mapping = mapping_experiment_abstracttest.c
        shared = {
            test_id
            for (test_id,) in self._session.query(mapping.abstracttest_id).filter(
                mapping.abstracttest_id.in_([row.id for row in experiment.abstract_tests]),
                mapping.experiment_id != experiment.id,
            )
        }
        return [row for row in experiment.abstract_tests if row.id not in shared]

    @staticmethod
    def __describes(row: AbstractTest, pin: dict, parameters: list[tuple[str, str]]) -> bool:
        """Whether the row already says exactly this about a test.

        An existing pin may differ: it records the version the experiment was created
        against. A row from before pins existed has none, and gets none.
        """
        # As sets: older reloads added the same entries to a row again and again
        same_parameters = {(entry.parameter_id, entry.value) for entry in row.parameters} == set(parameters)
        return same_parameters and all(getattr(row, key) is not None for key, value in pin.items() if value is not None)

    def update_experiment_run_status(self, experiment_run_ulid: str, status: int):
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == experiment_run_ulid).first()
        if experiment_run:
            experiment_run.status = status
            if status == StatusEnum.FINISHED or status == StatusEnum.INTERRUPTED:
                experiment_run.end_time = datetime.now(UTC)
            self._session.commit()

    def update_experiment_run_vm_instance(self, experiment_run_ulid: str, vm_instance_id: str):
        experiment_run = self._session.query(ExperimentRun).filter(ExperimentRun.id == experiment_run_ulid).first()
        if experiment_run:
            experiment_run.vm_instance_id = vm_instance_id
            self._session.commit()

    def sync_experiment(
        self, ulid: str, remote_ulid: str, abstract_tests_ulids: dict, remote_url: str, is_published: bool
    ):
        """Record where this experiment and its tests live on the server.

        The experiment's remote identity goes into its SyncMetadata row (read back
        via :class:`~adare.database.models.sync_identity.RemoteIdentityMixin`); each
        test's server ULID goes into ``AbstractTest.remote_ulid``. Both are mapped
        columns — publishing a run needs them after this session closes.
        """
        # Retrieve the experiment by its ULID
        experiment = self.get_experiment_by_ulid(ulid)

        apply_remote_identity(
            self._session,
            experiment,
            SyncMetadata,
            remote_ulid=remote_ulid,
            remote_url=remote_url,
            is_published=is_published,
        )

        # Iterate through the abstract tests ULIDs and update each corresponding AbstractTest object
        for test_name, test_ulid in abstract_tests_ulids.items():
            abstract_test = (
                self._session.query(AbstractTest)
                .select_from(Experiment)
                .join(Experiment.abstract_tests)
                .filter(AbstractTest.name == test_name, Experiment.id == experiment.id)
                .first()
            )
            if abstract_test:
                abstract_test.remote_ulid = test_ulid

        # Commit the changes to the session
        self._session.commit()

        return experiment

    def get_experiments(self, project_path: Path = None):
        # In the new architecture, experiments are already stored per-project
        # So we just return all experiments from the current project database
        return self._session.query(Experiment).all()

    def remove_fake_experiment_runs_by_experiment_name(self, project_path: Path, experiment_name: str) -> int:
        """
        Remove all fake experiment runs for a given experiment by name.

        Args:
            project_path: Path to the project containing the experiment
            experiment_name: Name of the experiment to clean fake runs for

        Returns:
            Number of fake runs removed
        """
        count, _paths = self.remove_fake_runs_of_experiment(project_path, experiment_name)
        return count

    def remove_fake_runs_of_experiment(self, project_path: Path, experiment_name: str) -> tuple[int, list[str]]:
        """
        Remove the finished fake runs of the experiment ``experiment_name`` and commit.

        Fake runs that may still be in use are kept: any not in a terminal status
        (PENDING, RUNNING, ...) and every dev session's run (its id is the session id,
        or its path is the session's run folder).

        Returns:
            (number of fake runs removed, their directory paths -- runs without one are not listed)

        Raises:
            ValueError: The experiment does not exist.
            RunReferencesUnavailableError: The dev sessions could not be read (nothing removed).
        """
        # Get the experiment
        experiment = self.get_experiment_by_project_and_name(project_path, experiment_name)
        if not experiment:
            raise ValueError(f'experiment "{experiment_name}" not found in project {project_path}')

        fake_runs = self.removable_fake_runs(experiment)
        paths = delete_runs(self._session, fake_runs)
        self._session.commit()
        return len(fake_runs), paths

    def removable_fake_runs(self, experiment: Experiment) -> list[ExperimentRun]:
        """The experiment's fake runs that are finished and belong to no dev session.

        The others may still be in use and are left out (and logged): any not in a
        terminal status (PENDING, RUNNING, ...) and every dev session's run.

        Raises:
            RunReferencesUnavailableError: The dev sessions could not be read.
        """
        from adare.backend.experiment.run_folders import TERMINAL_RUN_STATUSES, load_dev_session_refs

        dev_sessions = load_dev_session_refs()
        fake_runs: list[ExperimentRun] = []
        kept: list[ExperimentRun] = []
        for run in (
            self._session.query(ExperimentRun)
            .filter(ExperimentRun.experiment_id == experiment.id, ExperimentRun.fake)
            .all()
        ):
            in_use = run.status not in TERMINAL_RUN_STATUSES or dev_sessions.refers_to(run_id=run.id, path=run.path)
            (kept if in_use else fake_runs).append(run)
        if kept:
            log.warning(
                f'kept {len(kept)} fake run(s) of "{experiment.name}" that are still pending/running or belong '
                f'to a dev session: {", ".join(str(run.id) for run in kept)}'
            )
        return fake_runs

    def mark_run_as_published(self, run_ulid: str):
        """
        Mark an experiment run as published to the server.

        Args:
            run_ulid: ULID of the experiment run

        Returns:
            The updated ExperimentRun object
        """
        run = self._session.query(ExperimentRun).filter(ExperimentRun.id == run_ulid).first()
        if not run:
            from adare.exceptions import ExperimentRunNotFoundError

            raise ExperimentRunNotFoundError(
                log, f'Experiment run {run_ulid} not found', possible_solutions=['Check the run ULID']
            )

        run.published = True
        self._session.commit()
        log.info(f'Marked run {run_ulid} as published')
        return run
