"""Stardag: Declarative and composable DAG framework for Python.

Stardag provides a clean Python API for representing persistently stored assets
as a declarative Directed Acyclic Graph (DAG).

Basic usage::

    import stardag as sd

    @sd.task
    def get_range(limit: int) -> list[int]:
        return list(range(limit))

    @sd.task
    def get_sum(integers: sd.Depends[list[int]]) -> int:
        return sum(integers)

    task = get_sum(integers=get_range(limit=10))
    sd.build(task)
    print(task.target().load())  # 45

Core components:

- :func:`task` - Decorator for creating tasks from functions
- :class:`Task` - Task with automatic serialization and filesystem targets
- :class:`LoadableTask` - Abstract base for tasks with ``load() -> T``
- :class:`TargetTask` - Base class for tasks with typed target outputs
- :class:`CompletedTaskReferenceABC` - Depend on an already built task by its id
- :class:`CompletedExternalTaskABC` - Depend on an asset Stardag never builds
- :class:`Depends` - Dependency injection type annotation
- :func:`build` - Execute task and its dependencies
- :func:`register` - Register tasks without running them, printing a handle

See https://docs.stardag.com for full documentation.

TODO: Expand docstrings for all public API components.
"""

from stardag._core.alias_task import AliasedMetadata, AliasTask
from stardag._core.base_task import (
    BaseTask,
    LoadableTask,
    TargetTask,
    TaskSlug,
    TaskStruct,
    auto_namespace,
    flatten_task_struct,
    namespace,
)
from stardag._core.completed_external import CompletedExternalTaskABC
from stardag._core.completed_reference import CompletedTaskReferenceABC
from stardag._core.decorator import Depends, task
from stardag._core.hashable_set import HashableSet, HashSafeSetSerializer
from stardag._core.rehydrate import (
    TaskClassNotRegisteredError,
    TaskRehydrationError,
    task_from_body,
    task_from_registry_data,
)
from stardag._core.task import Task, get_default_relpath
from stardag._core.task_store_read import task_from_store
from stardag._core.task_store_format import TaskStoreError
from stardag._core.task_store_write import StoredTask, write_to_store
from stardag._core.task_ref import (
    TaskRef,
    TaskRefHydrationError,
    TaskRefNotHydratedError,
    TaskRefRegistryUnavailableError,
    clear_hydration_memo,
    resolve_refs,
    task_ref,
)
from stardag._core.validate import LoadValidator
from stardag._core.task_loads import TaskLoads
from stardag._version import __version__
from stardag._core.instance import check_serialization_stability
from stardag.base_model import StardagBaseModel, StardagField
from stardag.build import (
    build,
    build_aio,
    build_sequential,
    build_sequential_aio,
    register,
    register_aio,
)
from stardag.cancellation import cancellation_requested
from stardag.config import config_provider
from stardag.exceptions import (
    APIError,
    AuthenticationError,
    AuthorizationError,
    ExecutionCancelled,
    ExternalTaskIncompleteError,
    InstanceConflictError,
    PlanOnlyUnsupportedError,
    ReferenceBlockedError,
    ReferenceIncompleteError,
    ReferenceYieldedError,
    TaskNotRunnableError,
    ReferencesUnsupportedError,
    StardagError,
    ResumableInterruption,
    TokenExpiredError,
    UnstableSerializationError,
)
from stardag.polymorphic import (
    NakedPolymorphicFieldError,
    Polymorphic,
    StrictPolymorphicTypeError,
    SubClass,
)
from stardag.registry import registry_provider
from stardag.target import (
    DirectoryTarget,
    FileSystemTarget,
    FileTarget,
    LocalFileTarget,
    get_directory_target,
    get_file_target,
    target_factory_provider,
)

__all__ = [
    "__version__",
    "AliasedMetadata",
    "AliasTask",
    "APIError",
    "AuthenticationError",
    "AuthorizationError",
    "auto_namespace",
    "TargetTask",
    "BaseTask",
    "build",
    "build_aio",
    "build_sequential",
    "build_sequential_aio",
    "cancellation_requested",
    "CompletedExternalTaskABC",
    "CompletedTaskReferenceABC",
    "config_provider",
    "Depends",
    "DirectoryTarget",
    "FileSystemTarget",
    "FileTarget",
    "get_default_relpath",
    "get_directory_target",
    "get_file_target",
    "HashableSet",
    "HashSafeSetSerializer",
    "LoadableTask",
    "LoadValidator",
    "LocalFileTarget",
    "NakedPolymorphicFieldError",
    "namespace",
    "Polymorphic",
    "register",
    "register_aio",
    "registry_provider",
    "ExecutionCancelled",
    "PlanOnlyUnsupportedError",
    "ReferenceBlockedError",
    "ReferenceIncompleteError",
    "ReferenceYieldedError",
    "TaskNotRunnableError",
    "ExternalTaskIncompleteError",
    "ReferencesUnsupportedError",
    "InstanceConflictError",
    "UnstableSerializationError",
    "check_serialization_stability",
    "ResumableInterruption",
    "StardagError",
    "StardagBaseModel",
    "StardagField",
    "StrictPolymorphicTypeError",
    "SubClass",
    "Task",
    "TaskRehydrationError",
    "task_from_body",
    "TaskClassNotRegisteredError",
    "task_from_registry_data",
    "TaskRef",
    "TaskRefHydrationError",
    "TaskRefNotHydratedError",
    "TaskRefRegistryUnavailableError",
    "TaskSlug",
    "resolve_refs",
    "task_ref",
    "StoredTask",
    "TaskStoreError",
    "task_from_store",
    "write_to_store",
    "clear_hydration_memo",
    "TaskLoads",
    "TaskStruct",
    "target_factory_provider",
    "task",
    "TokenExpiredError",
    "flatten_task_struct",
]
