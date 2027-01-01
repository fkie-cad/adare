"""
AdareAPI - Facade for ADARE services.

Provides a unified API interface for web and CLI frontends.

Available API facades:
- api.devmode - Development mode operations
- api.testfunction - Test function management
- api.experiment - Experiment lifecycle operations
- api.manage - Database and system management
- api.environment - Environment configuration
- api.project - Project management
- api.show - Data retrieval and display
- api.vm - Virtual machine operations
- api.web - Web integration and sync
- api.system - Host resources, storage, usage history, run capacity

All API methods return Result[T] objects for consistent error handling.
"""

from functools import cached_property


class DevModeAPI:
    """Dev mode operations API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services.devmode import DevModeService

            service = DevModeService()
        self._service = service

    def start_session(self, request):
        """Start a new dev mode session."""
        return self._service.start_session(request)

    def stop_session(self, request):
        """Stop a dev mode session."""
        return self._service.stop_session(request)

    def list_sessions(self, request):
        """List all dev mode sessions."""
        return self._service.list_sessions(request)

    def get_state(self, request):
        """Get session state."""
        return self._service.get_state(request)

    def cleanup_stale_sessions(self, request):
        """Cleanup stale sessions."""
        return self._service.cleanup_stale_sessions(request)

    def reset_soft(self, request):
        """Soft reset: restore the initial external snapshot without an OS boot (QEMU) / reset variables (VirtualBox)."""
        return self._service.reset_soft(request)

    def reset_hard(self, request):
        """Hard reset: stop the VM, restore its initial snapshot, restart it and reconnect."""
        return self._service.reset_hard(request)

    def execute_action(self, request):
        """Execute a single action."""
        return self._service.execute_action(request)

    def execute_playbook(self, request):
        """Execute a playbook."""
        return self._service.execute_playbook(request)

    def create_checkpoint(self, request):
        """Create a checkpoint."""
        return self._service.create_checkpoint(request)

    def restore_checkpoint(self, request):
        """Restore a checkpoint."""
        return self._service.restore_checkpoint(request)

    def list_checkpoints(self, request):
        """List checkpoints."""
        return self._service.list_checkpoints(request)

    def delete_checkpoint(self, request):
        """Delete a checkpoint."""
        return self._service.delete_checkpoint(request)

    def update_testfunctions(self, request):
        """Update testfunctions."""
        return self._service.update_testfunctions(request)

    def restart_cv_server(self, request):
        """Restart CV server."""
        return self._service.restart_cv_server(request)

    def stop_cv_server(self, request):
        """Stop CV server."""
        return self._service.stop_cv_server(request)

    def execute_playbook_batch(self, request):
        """Execute batch of playbooks with checkpoint restoration."""
        return self._service.execute_playbook_batch(request)

    def resume_session(self, session_id, console_ulid=None):
        """Resume a specific dev mode session by ID."""
        return self._service.resume_session(session_id, console_ulid=console_ulid)

    def resume_most_recent(self, project_path, console_ulid=None):
        """Resume the most recently stopped dev mode session."""
        return self._service.resume_most_recent(project_path, console_ulid=console_ulid)

    def run_gui_agent(self, request, event_sink=None):
        """Drive the session VM toward a goal with the vision-LLM GUI agent.

        ``event_sink`` (optional) is a plain-sync callable that receives each
        progress event — used by the web server to broadcast a live view.
        """
        return self._service.run_gui_agent(request, event_sink=event_sink)

    def run_gui_author(self, request):
        """Author a playbook from human text steps (no VLM planner)."""
        return self._service.run_gui_author(request)

    def record_session(self, request):
        """Record what a person does in the session VM until Ctrl-C, as a playbook (blocking)."""
        return self._service.record_session(request)

    def convert_recording(self, request):
        """Turn an earlier recording into a playbook again."""
        return self._service.convert_recording(request)

    def compare_files(self, request):
        """Whether the session VM changed the same files as the person in a recording."""
        return self._service.compare_files(request)

    def serve_mcp(self, request):
        """Serve the session VM as a GUI-automation MCP server (blocking)."""
        return self._service.serve_mcp(request)

    def author_playbook(self, request):
        """LLM-author a UI-action playbook for the session VM (author/validate/replay/repair)."""
        return self._service.author_playbook(request)


class TestFunctionAPI:
    """Testfunction operations API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import testfunction_service

            service = testfunction_service.TestfunctionService()
        self._service = service

    def create(self, request):
        """Create a new testfunction."""
        return self._service.create(request)

    def load(self, request):
        """Load a testfunction."""
        return self._service.load(request)

    def remove(self, name, force=False):
        """Remove a testfunction."""
        return self._service.remove(name, force=force)

    def list_all(self):
        """List all testfunctions."""
        return self._service.list_all()

    def exists(self, name):
        """Check if testfunction exists."""
        return self._service.exists(name)

    def get_usage(self, name):
        """Get testfunction usage."""
        return self._service.get_usage(name)


class ExperimentAPI:
    """Experiment operations API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import experiment_service

            service = experiment_service.ExperimentService()
        self._service = service

    def create(self, request):
        """Create a new experiment."""
        return self._service.create(request)

    def load(self, request):
        """Load an experiment."""
        return self._service.load(request)

    def clone(self, request):
        """Clone an experiment."""
        return self._service.clone(request)

    def remove(self, request):
        """Remove an experiment."""
        return self._service.remove(request)

    def clean(self, project_path, name):
        """Clean experiment build artifacts."""
        return self._service.clean(project_path, name)

    def example(self, project_path, name):
        """Create example experiment."""
        return self._service.example(project_path, name)

    async def run(self, project_path, name, environment_name):
        """Run experiment in the background."""
        return await self._service.run(project_path, name, environment_name)

    async def run_to_completion(self, project_path, name, environment_name):
        """Run experiment and wait until it has finished."""
        return await self._service.run_to_completion(project_path, name, environment_name)

    def ensure_verify_setup(self, project_path, environment_name):
        """Idempotently prep the built-in verify_vm experiment for an environment."""
        return self._service.ensure_verify_setup(project_path, environment_name)

    def get_or_create_verify_scratch(self):
        """Return a freestanding scratch directory for project-less verify runs."""
        return self._service.get_or_create_verify_scratch()

    def add_environments(self, request):
        """Add environments to experiment."""
        return self._service.add_environments(request)

    def remove_environments(self, request):
        """Remove environments from experiment."""
        return self._service.remove_environments(request)

    def list_all(self, project_path):
        """List all experiments."""
        return self._service.list_all(project_path)

    def validate(self, request):
        """Validate experiment configuration and integrity."""
        return self._service.validate(request)

    def get_by_name(self, project_path, name):
        """Get experiment by name."""
        return self._service.get_by_name(project_path, name)

    def get_by_id(self, project_path, experiment_id):
        """Get experiment by ID."""
        return self._service.get_by_id(project_path, experiment_id)

    def read_playbook(self, request):
        """Read an experiment's playbook YAML (disk, DB fallback)."""
        return self._service.read_playbook(request)

    def validate_playbook(self, request):
        """Statically validate a playbook YAML string (no VM)."""
        return self._service.validate_playbook(request)

    def write_playbook(self, request):
        """Validate, write, and DB-re-ingest an experiment's playbook YAML."""
        return self._service.write_playbook(request)


class ManageAPI:
    """Database and system management API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import manage_service

            service = manage_service.ManageService()
        self._service = service

    def get_db_status(self):
        """Check database system status."""
        return self._service.get_db_status()

    def init_db(self):
        """Initialize the database system."""
        return self._service.init_db()

    def repair_db(self):
        """Repair the database system."""
        return self._service.repair_db()

    def migrate_db(self, quiet=False):
        """Apply pending schema migrations to global + project databases."""
        return self._service.migrate_db(quiet=quiet)

    def clean_install_db(self, force=False):
        """Perform clean database installation."""
        return self._service.clean_install_db(force=force)

    def reset_db(self):
        """Reset the database."""
        return self._service.reset_db()

    def compact_db(self, project=None, all_databases=False, dry_run=False, progress=None):
        """Strip screenshot copies from old action results and VACUUM the database(s)."""
        return self._service.compact_db(
            project=project, all_databases=all_databases, dry_run=dry_run, progress=progress
        )

    def check_db(self, project=None, all_databases=False):
        """Read-only database health check (quick_check, foreign keys, orphaned rows)."""
        return self._service.check_db(project=project, all_databases=all_databases)

    def reset_all_vms(self, force=False):
        """Reset all VMs."""
        return self._service.reset_all_vms(force=force)

    def refresh_vm_runtime(self, project_path=None):
        """Refresh VM runtime."""
        return self._service.refresh_vm_runtime(project_path=project_path)

    def build_vm_runtime_wheels(self, project_path=None):
        """Build VM runtime wheels."""
        return self._service.build_vm_runtime_wheels(project_path=project_path)


class EnvironmentAPI:
    """Environment configuration API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import environment_service

            service = environment_service.EnvironmentService()
        self._service = service

    def load(self, request):
        """Load an environment."""
        return self._service.load(request)

    def extend(self, request):
        """Extend an environment (or VM) into a new environment (declarative mode)."""
        return self._service.extend(request)

    def create(self, request):
        """Create a new environment."""
        return self._service.create(request)

    def publish_prepare(
        self,
        project_path,
        name,
        vm_url,
        vm_format=None,
        verify_url=False,
        compress=False,
        source_profile=None,
        source_iso_sha256=None,
    ):
        """Convert a local-path baked environment into a publish-ready URL one."""
        return self._service.publish_prepare(
            project_path,
            name,
            vm_url,
            vm_format=vm_format,
            verify_url=verify_url,
            compress=compress,
            source_profile=source_profile,
            source_iso_sha256=source_iso_sha256,
        )

    def recipe_byo(self, project_path, name, iso_name=None, iso_notes=None):
        """Convert a recipe environment's local ISO path into a consumer-supplied one."""
        from adare.services.environment_recipe_byo import recipe_byo

        return recipe_byo(project_path, name, iso_name=iso_name, iso_notes=iso_notes)

    def delete(self, identifier, force=False):
        """Delete an environment."""
        return self._service.delete(identifier, force=force)

    def list_all(self):
        """List all environments."""
        return self._service.list_all()

    def get_by_id(self, ulid):
        """Get environment by ID."""
        return self._service.get_by_id(ulid)

    def get_by_name(self, name):
        """Get environment by name."""
        return self._service.get_by_name(name)

    def list_os_profiles(self):
        """List available OS profiles for building recipe environments."""
        return self._service.list_os_profiles()


class ProjectAPI:
    """Project management API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import project_service

            service = project_service.ProjectService()
        self._service = service

    def create(self, request):
        """Create a new project."""
        return self._service.create(request)

    def remove(self, request):
        """Remove a project."""
        return self._service.remove(request)

    def list_all(self):
        """List all projects."""
        return self._service.list_all()

    def get_by_path(self, path):
        """Get project by path."""
        return self._service.get_by_path(path)


class ShowAPI:
    """Data retrieval and display API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import show_service

            service = show_service.ShowService()
        self._service = service

    def list_runs(self, request=None):
        """List all runs."""
        return self._service.list_runs(request)

    def get_run_steps(self, ulid):
        """The steps of a run: what was searched, found and why, and what happened (see ShowService)."""
        return self._service.get_run_steps(ulid)

    def get_run(self, ulid=None, latest_in_project=False, project_path=None):
        """Get run details."""
        return self._service.get_run(ulid=ulid, latest_in_project=latest_in_project, project_path=project_path)

    def remove_run(self, request):
        """Remove a run."""
        return self._service.remove_run(request)

    def prune_runs(self, request):
        """List or remove run folders without a database row (and fake runs)."""
        return self._service.prune_runs(request)

    def get_run_files(self, ulid):
        """Resolve a run's on-disk directory and known artifact file paths."""
        return self._service.get_run_files(ulid)

    def list_projects(self):
        """List all projects."""
        return self._service.list_projects()

    def list_environments(self):
        """List all environments."""
        return self._service.list_environments()

    def get_environment(self, name):
        """Get environment details."""
        return self._service.get_environment(name)

    def list_experiments(self, tags=None):
        """List all experiments, optionally filtered by tags."""
        return self._service.list_experiments(tags=tags)

    def get_experiment(self, name=None, ulid=None, dotnotation=None):
        """Get experiment details."""
        return self._service.get_experiment(name=name, ulid=ulid, dotnotation=dotnotation)

    def list_testfunctions(self, file_name=None):
        """List all testfunctions."""
        return self._service.list_testfunctions(file_name=file_name)

    def get_testfunction(self, dotnotation):
        """Get testfunction details."""
        return self._service.get_testfunction(dotnotation)


class VMAPI:
    """Virtual machine operations API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import vm_service

            service = vm_service.VMService()
        self._service = service

    def load(self, request):
        """Load a VM from file."""
        return self._service.load(request)

    def list_all(self):
        """List all VMs."""
        return self._service.list_all()

    def get_by_id(self, vm_id):
        """Get VM by ID."""
        return self._service.get_by_id(vm_id)

    def get_by_name(self, name):
        """Get VM by name."""
        return self._service.get_by_name(name)

    def delete(self, vm_id, force=False):
        """Delete a VM."""
        return self._service.delete(vm_id, force=force)

    def clear_all(self, force=False):
        """Clear all VMs."""
        return self._service.clear_all(force=force)

    def clear_by_environment(self, environment_ulid, force=False):
        """Clear VMs by environment."""
        return self._service.clear_by_environment(environment_ulid, force=force)

    def list_instances(self, vm_id=None):
        """List VM instances."""
        return self._service.list_instances(vm_id=vm_id)

    def get_instance_by_id(self, instance_id):
        """Get VM instance by ID."""
        return self._service.get_instance_by_id(instance_id)

    async def remove_instance(self, instance_id, force=False):
        """Remove a VM instance (async); ``force`` also removes a running one."""
        return await self._service.remove_instance(instance_id, force=force)

    async def remove_all_stopped_instances(self):
        """Remove all stopped VM instances (async)."""
        return await self._service.remove_all_stopped_instances()

    def get_instance_usage(self):
        """Get VM instance usage."""
        return self._service.get_instance_usage()

    def list_snapshots(self, instance_id=None):
        """List VM snapshots."""
        return self._service.list_snapshots(instance_id=instance_id)

    def delete_snapshot(self, instance_id, snapshot_name):
        """Delete a VM snapshot."""
        return self._service.delete_snapshot(instance_id, snapshot_name)

    async def test_ova(self, request):
        """Test an OVA file (async)."""
        return await self._service.test_ova(request)

    async def test_registered_vm(self, request):
        """Test a registered VM's compatibility with ADARE (async)."""
        return await self._service.test_registered_vm(request)


class WebAPI:
    """Web integration and sync API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services import web_service

            service = web_service.WebService()
        self._service = service

    def login(self):
        """Login to web service."""
        return self._service.login()

    def logout(self):
        """Logout from web service."""
        return self._service.logout()

    def get_status(self):
        """Get web service status."""
        return self._service.get_status()

    def download_environment(self, request):
        """Download environment from web."""
        return self._service.download_environment(request)

    def download_experiment(self, request):
        """Download experiment from web."""
        return self._service.download_experiment(request)

    def download_testfunction(self, request):
        """Download testfunction from web."""
        return self._service.download_testfunction(request)

    def sync(self, request=None):
        """Sync with web service."""
        return self._service.sync(request)

    def publish_run(self, request):
        """Publish run to web."""
        return self._service.publish_run(request)

    def check_experiment(self, request):
        """Check experiment on web."""
        return self._service.check_experiment(request)

    def check_run(self, request):
        """Check run on web."""
        return self._service.check_run(request)

    def download_bundle(self, request):
        """Download experiment bundle."""
        return self._service.download_bundle(request)

    def submit_experiment(self, request):
        """Submit experiment as PR."""
        from adare.services.submit_service import SubmitService

        return SubmitService().submit_experiment(request)

    def submit_testfunction(self, request):
        """Submit testfunction as PR."""
        from adare.services.submit_service import SubmitService

        return SubmitService().submit_testfunction(request)

    def submit_environment(self, request):
        """Submit environment as PR."""
        from adare.services.submit_service import SubmitService

        return SubmitService().submit_environment(request)

    def precheck_submission(self, entity_type, name):
        """Classify a create submission by name before opening a PR."""
        from adare.services.submit_service import SubmitService

        return SubmitService().precheck_submission(entity_type, name)


class SystemAPI:
    """Host resources, storage, usage history and run capacity API."""

    def __init__(self, service=None):
        if service is None:
            from adare.services.system_service import SystemService

            service = SystemService()
        self._service = service

    def get_resources(self):
        """Live CPU, memory, disk and running VMs."""
        return self._service.get_resources()

    def get_storage(self, refresh=False):
        """Disk usage of ADARE's directories, run disks by owner, projects."""
        return self._service.get_storage(refresh=refresh)

    def get_history(self, hours=24):
        """Host usage history."""
        return self._service.get_history(hours=hours)

    def get_run_usage(self, environment_name=None, limit=100):
        """Measured resource usage of recent runs."""
        return self._service.get_run_usage(environment_name=environment_name, limit=limit)

    def get_capacity(self):
        """How many more runs of each environment fit."""
        return self._service.get_capacity()


class AdareAPI:
    """
    Main ADARE API facade.

    Provides unified API interface for web and CLI frontends.

    Available facades:
    - api.devmode - Development mode operations
    - api.testfunction - Test function management
    - api.experiment - Experiment lifecycle operations
    - api.manage - Database and system management
    - api.environment - Environment configuration
    - api.project - Project management
    - api.show - Data retrieval and display
    - api.vm - Virtual machine operations
    - api.web - Web integration and sync
    - api.system - Host resources, storage, usage history, run capacity
    """

    @cached_property
    def devmode(self):
        return DevModeAPI()

    @cached_property
    def testfunction(self):
        return TestFunctionAPI()

    @cached_property
    def experiment(self):
        return ExperimentAPI()

    @cached_property
    def manage(self):
        return ManageAPI()

    @cached_property
    def environment(self):
        return EnvironmentAPI()

    @cached_property
    def project(self):
        return ProjectAPI()

    @cached_property
    def show(self):
        return ShowAPI()

    @cached_property
    def vm(self):
        return VMAPI()

    @cached_property
    def web(self):
        return WebAPI()

    @cached_property
    def system(self):
        return SystemAPI()
