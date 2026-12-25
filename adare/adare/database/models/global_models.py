"""
Global database models for shared resources.

This module defines SQLAlchemy ORM classes for globally shared resources
such as VMs, environments, test functions, and project metadata.
These models are stored in the global database and shared across all projects.
"""

from pathlib import Path

import ulid
from sqlalchemy import (
    CHAR,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import backref, declarative_base, relationship
from sqlalchemy_serializer import SerializerMixin

from adare.database.models.sync_identity import RemoteIdentityMixin
from adarelib.constants import StatusEnum, VmInstanceStatus

# Create separate base for global models
GlobalBase = declarative_base()

StatusEnumType = SAEnum(StatusEnum, name="statusenum")
SyncStatusEnum = SAEnum('pending', 'synced', 'failed', 'local_only', name="syncstatusenum")
SyncDirectionEnum = SAEnum('push', 'pull', 'bidirectional', name="syncdirectionenum")
VmInstanceStatusType = SAEnum('active', 'available', 'cleanup_pending', name="vminstancestatusenum")

# Global mapping tables
mapping_environment_tag = Table(
    "mapping_environment_tag",
    GlobalBase.metadata,
    Column("environment_id", ForeignKey("environment.id")),
    Column("tag_id", ForeignKey("tag.id")),
)

mapping_testfunction_testparameter = Table(
    "mapping_testfunction_testparameter",
    GlobalBase.metadata,
    Column("test_function_id", ForeignKey("test_function.id")),
    Column("test_parameter_id", ForeignKey("test_parameter.id")),
)

mapping_postsetupinstallation_environment = Table(
    "mapping_postsetupinstallation_environment",
    GlobalBase.metadata,
    Column("postsetupinstallation_id", ForeignKey("post_setup_installation.id")),
    Column("environment_id", ForeignKey("environment.id")),
    # Order of the step in the environment file. Lives on the mapping row because one
    # step row is shared by every environment that has an identical step.
    Column("position", Integer, nullable=False, default=0, server_default='0'),
)


class SyncMetadata(SerializerMixin, GlobalBase):
    """
    Metadata for tracking synchronization state of entities with remote instances.
    """

    __tablename__ = 'sync_metadata'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))

    # Sync timing
    last_sync_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=func.now())

    # Sync state
    sync_status = Column(SyncStatusEnum, default='pending')
    sync_direction = Column(SyncDirectionEnum, default='push')
    failure_reason = Column(String, nullable=True)

    # Remote tracking
    remote_id = Column(String, nullable=True)
    remote_url = Column(String, nullable=True)

    def __str__(self):
        return f"SyncMetadata({self.id})"

    def __repr__(self):
        return f"<SyncMetadata(id='{self.id}', status='{self.sync_status}')>"

    @hybrid_property
    def is_synced(self):
        return self.sync_status == 'synced'

    @hybrid_property
    def needs_sync(self):
        return self.sync_status in ['pending', 'failed']


class Tag(SerializerMixin, GlobalBase):
    """
    Tag for categorizing environments and other global entities.
    """

    __tablename__ = 'tag'
    RELATIONSHIPS_TO_DICT = True
    serialize_rules = ('-id',)

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False, unique=True, index=True)

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<Tag(name='{self.name}')>"


class PostSetupInstallation(SerializerMixin, GlobalBase):
    """
    Post-setup installation command for environments.
    """

    __tablename__ = 'post_setup_installation'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    command = Column(String, nullable=False)
    shell = Column(Boolean, default=False)
    cwd = Column(String, nullable=True, default=None)
    admin = Column(Boolean, nullable=False, default=False, server_default='0')
    allow_failure = Column(Boolean, nullable=False, default=False, server_default='0')
    timeout = Column(Float, nullable=True, default=None)

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<PostSetupInstallation(name='{self.name}',description='{self.description}',command='{self.command}')>"


class TestParameter(SerializerMixin, GlobalBase):
    """
    Defines a parameter for test functions, including type and description.
    """

    __tablename__ = 'test_parameter'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False, unique=True, index=True)
    dtype = Column(String, nullable=False)
    description = Column(String, nullable=True)
    optional = Column(Boolean, default=False)

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<TestParameter(name='{self.name}',dtype='{self.dtype}')>"


class TestFunctionFile(RemoteIdentityMixin, SerializerMixin, GlobalBase):
    """
    Represents a file containing one or more test functions, with metadata and hash.
    """

    __tablename__ = 'test_function_file'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False, unique=True, index=True)
    path = Column(String, unique=True, nullable=False)
    requirements_path = Column(String, nullable=True)
    sha256hash = Column(String, nullable=False)
    description = Column(String, nullable=True, default=None)

    # Immutable version counter. Bumped (never overwritten) each time the file's
    # content changes; the retained snapshots live in TestFunctionFileVersion.
    version = Column(Integer, nullable=False, default=1, server_default='1')

    sync_metadata_id = Column(CHAR(26), ForeignKey('sync_metadata.id', ondelete='CASCADE'), nullable=True)
    sync_metadata = relationship("SyncMetadata", backref="test_function_file")

    @hybrid_property
    def num_functions(self):
        return len(self.test_functions)

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<TestFunctionFile(name='{self.name}',description='{self.description}')>"


class TestFunction(SerializerMixin, GlobalBase):
    """
    Represents a test function definition, including its parameters and file association.
    """

    __tablename__ = 'test_function'
    RELATIONSHIPS_TO_DICT = True
    serialize_rules = ('-id',)

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    type = Column(String, nullable=False)
    name = Column(String, nullable=False, index=True)
    description = Column(String, nullable=True)
    sha256hash = Column(String, nullable=False)

    # Stable identity = this ULID (referenced by experiments). A content change
    # bumps `version` in place and appends a TestFunctionVersion row — the ULID
    # never changes. `is_current` is flipped to False (not deleted) when the
    # method vanishes from source, so prior experiment references never dangle.
    version = Column(Integer, nullable=False, default=1, server_default='1')
    is_current = Column(Boolean, nullable=False, default=True, server_default='1')

    file_id = Column(CHAR(26), ForeignKey('test_function_file.id'), nullable=False)
    file = relationship(TestFunctionFile, backref=backref("test_functions", cascade="all, delete-orphan"))

    parameters = relationship(TestParameter, secondary=mapping_testfunction_testparameter, backref='test_functions')

    @hybrid_property
    def dotnotation(self):
        # A name may carry its prefix itself (visual.exists)
        return self.name if '.' in self.name else f"{Path(self.file.name).stem}.{self.name}"

    @hybrid_property
    def num_parameters(self):
        return len(self.parameters)

    def __str__(self):
        return self.dotnotation

    def __repr__(self):
        return f"<TestFunction(name='{self.dotnotation}',description='{self.description}')>"


class TestFunctionFileVersion(SerializerMixin, GlobalBase):
    """
    Snapshot registry for a testfunction *file* (collection). One row per
    retained version: which sha256 the whole collection had at that version and
    where the on-disk copy of that version was kept. Old versions are never
    pruned (forensic tool; snapshots are cheap .py files).
    """

    __tablename__ = 'test_function_file_version'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    file_id = Column(CHAR(26), ForeignKey('test_function_file.id', ondelete='CASCADE'), nullable=False)
    file = relationship(TestFunctionFile, backref=backref("versions", cascade="all, delete-orphan"))

    version = Column(Integer, nullable=False)
    sha256hash = Column(String, nullable=False)
    snapshot_dir = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=True, default=func.now())

    __table_args__ = (UniqueConstraint('file_id', 'version', name='uq_test_function_file_version'),)

    def __repr__(self):
        return f"<TestFunctionFileVersion(file_id='{self.file_id}', version={self.version})>"


class TestFunctionVersion(SerializerMixin, GlobalBase):
    """
    Per-method version history. Answers "what version is this test method" and
    is the per-method pin source. `file_version` records which file version
    introduced this method hash.
    """

    __tablename__ = 'test_function_version'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    test_function_id = Column(CHAR(26), ForeignKey('test_function.id', ondelete='CASCADE'), nullable=False)
    test_function = relationship(TestFunction, backref=backref("versions", cascade="all, delete-orphan"))

    version = Column(Integer, nullable=False)
    sha256hash = Column(String, nullable=False)
    file_version = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=True, default=func.now())

    __table_args__ = (UniqueConstraint('test_function_id', 'version', name='uq_test_function_version'),)

    def __repr__(self):
        return f"<TestFunctionVersion(test_function_id='{self.test_function_id}', version={self.version})>"


class OsInfo(SerializerMixin, GlobalBase):
    """
    Operating system information for VMs and environments.
    """

    __tablename__ = 'os_info'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    platform = Column(String, nullable=False)
    os = Column(String, nullable=True)
    distribution = Column(String, nullable=True)
    version = Column(String, nullable=True)
    language = Column(String, nullable=True)
    architecture = Column(String, nullable=True, default='x86_64')
    details = Column(String, nullable=True)

    def __str__(self):
        return f"{self.platform} {self.distribution} {self.version}".strip()

    def __repr__(self):
        return f"<OsInfo(platform='{self.platform}', distribution='{self.distribution}', version='{self.version}')>"


class Project(SerializerMixin, GlobalBase):
    """
    Project metadata stored in global database.
    """

    __tablename__ = 'project'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, unique=True)
    description = Column(String)
    path = Column(String, unique=True)

    def __repr__(self):
        return f"<Project(name='{self.name}',description='{self.description}',path='{self.path}')>"


class Vm(SerializerMixin, GlobalBase):
    """
    Virtual machine definition stored globally.
    """

    __tablename__ = 'vm'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False, unique=True, index=True)
    file = Column(String, nullable=False, unique=True)
    hash = Column(String, nullable=False)
    description = Column(String, nullable=True)

    # Hypervisor configuration
    hypervisor = Column(String, nullable=False, default='virtualbox', server_default='virtualbox')

    # Build provenance. 'baked' = disk was loaded as a frozen artifact (default,
    # unchanged behaviour). 'recipe' = disk was built from a declarative recipe;
    # recipe_hash anchors the reproducible integrity identity while `hash` stays
    # the per-run forensic record of the produced disk. iso_sha256/profile_name
    # make a recipe-built disk traceable to its build inputs.
    build_source = Column(String, nullable=False, default='baked', server_default='baked')
    recipe_hash = Column(String, nullable=True, index=True)
    iso_sha256 = Column(String, nullable=True)
    profile_name = Column(String, nullable=True)
    # The image record (JSON; see adare.backend.vm.image_record): how the disk was
    # built, its package list summary, where it is published, checks run on it.
    build_record = Column(Text, nullable=True)

    # Snapshot configuration
    use_snapshots = Column(Boolean, default=True)

    # OS information
    osinfo_id = Column(CHAR(26), ForeignKey('os_info.id', ondelete='RESTRICT'), nullable=True)
    osinfo = relationship(OsInfo, backref=backref("vms"))

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<Vm(name='{self.name}',file='{self.file}',hash='{self.hash}')>"


class VmSnapshot(SerializerMixin, GlobalBase):
    """
    VM snapshot information.
    """

    __tablename__ = 'vm_snapshot'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    snapshot_type = Column(String, nullable=True, index=True)  # 'base' or 'experiment'
    vbox_uuid = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=True, default=func.now())

    vm_id = Column(CHAR(26), ForeignKey('vm.id', ondelete='CASCADE'), nullable=True)
    vm = relationship(Vm, backref=backref("snapshots", cascade="all, delete-orphan"))

    # Optional reference to VM instance for instance-specific snapshots
    vm_instance_id = Column(CHAR(26), ForeignKey('vm_instance.id', ondelete='CASCADE'), nullable=True)
    vm_instance = relationship("VmInstance", backref=backref("snapshots", cascade="all, delete-orphan"))

    # Composite indexes for common query patterns
    __table_args__ = (
        Index('idx_snapshot_instance_type', 'vm_instance_id', 'snapshot_type'),
        Index('idx_snapshot_instance_name', 'vm_instance_id', 'name'),
        Index('idx_snapshot_vm_type', 'vm_id', 'snapshot_type'),
    )

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<VmSnapshot(name='{self.name}', vm='{self.vm.name if self.vm else None}')>"


class VmInstance(SerializerMixin, GlobalBase):
    """
    VM instance tracking for concurrent experiment support.

    Tracks individual VM instances created from base VMs,
    enabling multiple experiments to run concurrently with the same environment.
    Supports both VirtualBox and QEMU hypervisors.
    """

    __tablename__ = 'vm_instance'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))

    # Reference to base VM this instance was created from
    vm_id = Column(CHAR(26), ForeignKey('vm.id', ondelete='CASCADE'), nullable=False)
    vm = relationship(Vm, backref=backref("instances", cascade="all, delete-orphan"))

    # Hypervisor-specific identifiers
    # VirtualBox uses vbox_uuid, QEMU uses instance_name as identifier
    vbox_uuid = Column(String, nullable=True, unique=True, index=True)
    instance_name = Column(String, nullable=False, unique=True, index=True)

    # Experiment tracking
    current_experiment_run_id = Column(String, nullable=True, index=True)
    websocket_port = Column(Integer, nullable=True, index=True)
    # PID of the process that holds this instance while it is active. Lets
    # reconciliation tell a crashed run's leftover row from one a live process
    # (possibly another `adare` invocation) is still setting up.
    owner_pid = Column(Integer, nullable=True)

    # Instance lifecycle - uses enum for database-level constraint
    status = Column(VmInstanceStatusType, nullable=False, default='active', index=True)
    created_at = Column(DateTime, nullable=False, default=func.now())
    last_used_at = Column(DateTime, nullable=False, default=func.now())

    # Snapshot configuration for this instance
    base_snapshot_name = Column(String, nullable=True)
    use_snapshots = Column(Boolean, default=True)

    # Composite indexes for common query patterns
    __table_args__ = (
        Index('idx_vm_instance_vm_status', 'vm_id', 'status'),
        Index('idx_vm_instance_experiment', 'current_experiment_run_id', 'status'),
        Index('idx_vm_instance_port', 'websocket_port', 'status'),
        # Enforces at the DB layer (the only thing atomic across separate OS
        # processes/connections) that no two *active* instances share a port.
        # Scoped to status='active' so releasing a port (websocket_port=None)
        # or stale values on non-active rows never trips the constraint.
        Index(
            'idx_vm_instance_active_websocket_port', 'websocket_port', unique=True, sqlite_where=(status == 'active')
        ),
    )

    def __str__(self):
        return str(self.instance_name)

    def __repr__(self):
        return f"<VmInstance(name='{self.instance_name}', vm='{self.vm.name if self.vm else None}', status='{self.status}')>"

    @hybrid_property
    def hypervisor_identifier(self) -> str:
        """
        Returns the appropriate identifier for the hypervisor type.

        VirtualBox uses vbox_uuid, QEMU uses instance_name.
        This provides a polymorphic way to identify instances across hypervisors.
        """
        if self.vbox_uuid:
            return self.vbox_uuid
        return self.instance_name

    @hybrid_property
    def is_available(self) -> bool:
        return self.status == 'available'

    @hybrid_property
    def is_active(self) -> bool:
        return self.status == 'active'

    @hybrid_property
    def is_cleanup_pending(self) -> bool:
        return self.status == 'cleanup_pending'

    def mark_available(self):
        """Mark instance as available for reuse."""
        self.status = 'available'
        self.current_experiment_run_id = None
        self.owner_pid = None
        self.last_used_at = func.now()

    def mark_active(self, experiment_run_id: str):
        """Mark instance as active for an experiment."""
        self.status = 'active'
        self.current_experiment_run_id = experiment_run_id
        self.last_used_at = func.now()

    def mark_cleanup_pending(self):
        """Mark instance for cleanup."""
        self.status = 'cleanup_pending'

    def get_status_enum(self) -> VmInstanceStatus:
        """Return the status as a VmInstanceStatus enum value."""
        return VmInstanceStatus.from_string(self.status)


class Environment(RemoteIdentityMixin, SerializerMixin, GlobalBase):
    """
    Environment definition stored globally.
    """

    __tablename__ = 'environment'
    RELATIONSHIPS_TO_DICT = True

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    # Not unique on its own: reloading a changed environment file keeps the old
    # row as a superseded version (runs still reference it). Only one *current*
    # version per name is allowed -- see idx_environment_current_name.
    name = Column(String, nullable=False, index=True)
    description = Column(String, nullable=True)

    # VM relationship
    vm_id = Column(CHAR(26), ForeignKey('vm.id', ondelete='RESTRICT'), nullable=True)
    vm = relationship(Vm, backref=backref("environments"))

    # In file order. Written by EnvironmentDbApi.create_environment_version (which fills the
    # mapping table's `position`); do not assign to it directly.
    installations = relationship(
        PostSetupInstallation,
        secondary=mapping_postsetupinstallation_environment,
        order_by=mapping_postsetupinstallation_environment.c.position,
    )

    file = Column(String, nullable=True)
    sha256hash = Column(String, nullable=True)
    hypervisor = Column(String, nullable=False, default='virtualbox', server_default='virtualbox')

    # Disk hash this version was loaded against. Vm rows are shared by every
    # environment using the same disk, and a forced rebuild can replace that
    # disk in place; pinning the hash here lets a run detect that its
    # environment version no longer matches the registered disk.
    vm_hash = Column(String, nullable=True)

    created_at = Column(DateTime, nullable=True, default=func.now())
    # Set when a newer version of the same name is loaded. NULL = current.
    superseded_at = Column(DateTime, nullable=True, index=True)

    tags = relationship(Tag, secondary=mapping_environment_tag)

    sync_metadata_id = Column(CHAR(26), ForeignKey('sync_metadata.id', ondelete='CASCADE'), nullable=True)
    sync_metadata = relationship("SyncMetadata", backref="environment")

    __table_args__ = (Index('idx_environment_current_name', 'name', unique=True, sqlite_where=superseded_at.is_(None)),)

    @hybrid_property
    def is_current(self) -> bool:
        return self.superseded_at is None

    @is_current.expression  # type: ignore[no-redef]
    def is_current(cls):
        return cls.superseded_at.is_(None)

    def __str__(self):
        return str(self.name)

    def __repr__(self):
        return f"<Environment(name='{self.name}',description='{self.description}')>"


class ResourceSample(SerializerMixin, GlobalBase):  # type: ignore[misc,valid-type]
    """
    One point-in-time reading of the host's load, taken by the web server's
    resource sampler. The history behind the web UI's usage charts.
    """

    __tablename__ = 'resource_sample'

    id = Column(Integer, primary_key=True, autoincrement=True)
    taken_at = Column(DateTime, nullable=False, index=True)

    cpu_percent = Column(Float, nullable=False)  # whole host, 0-100
    load_1m = Column(Float, nullable=True)
    memory_total_bytes = Column(Integer, nullable=False)
    memory_used_bytes = Column(Integer, nullable=False)
    disk_total_bytes = Column(Integer, nullable=False)  # filesystem holding the ADARE state
    disk_used_bytes = Column(Integer, nullable=False)

    # QEMU processes ADARE started (runs, dev sessions, builds)
    vm_count = Column(Integer, nullable=False, default=0)
    vm_rss_bytes = Column(Integer, nullable=False, default=0)
    vm_cpu_percent = Column(Float, nullable=False, default=0.0)  # in cores x 100, like `top`


class RunResourceUsage(SerializerMixin, GlobalBase):  # type: ignore[misc,valid-type]
    """
    What one machine of one experiment run actually consumed, measured while it
    ran. Lives in the global database (not the project's) because capacity
    planning looks across every project's runs of an environment.
    """

    __tablename__ = 'run_resource_usage'

    id = Column(CHAR(26), primary_key=True, default=lambda: str(ulid.ULID()))
    experiment_run_id = Column(String, nullable=False, index=True)
    machine = Column(String, nullable=True)  # machine key of a multi-machine run, NULL for single-VM
    instance_name = Column(String, nullable=False)
    environment_id = Column(String, nullable=True, index=True)
    environment_name = Column(String, nullable=True, index=True)
    project_path = Column(String, nullable=True)
    experiment_name = Column(String, nullable=True)

    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime, nullable=True)
    samples = Column(Integer, nullable=False, default=0)

    # Configured size of the VM
    vm_cpus = Column(Integer, nullable=True)
    vm_memory_mb = Column(Integer, nullable=True)

    # Measured on the QEMU process
    peak_rss_bytes = Column(Integer, nullable=False, default=0)
    avg_cpu_percent = Column(Float, nullable=False, default=0.0)  # in cores x 100
    peak_cpu_percent = Column(Float, nullable=False, default=0.0)

    # Physical size of the run's disk files (copy + overlay) when the VM stopped
    disk_bytes = Column(Integer, nullable=True)

    __table_args__ = (Index('idx_run_usage_env_started', 'environment_name', 'started_at'),)
