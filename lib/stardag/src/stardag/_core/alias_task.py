import base64
import warnings
from functools import cached_property
from pickle import dumps as pickle_dumps
from typing import TYPE_CHECKING, Any, Generic, Type, Union, get_args
from uuid import UUID

from pydantic import BaseModel, SerializationInfo, ValidationInfo, model_validator

from stardag._core.task import LoadedT, Task
from stardag._core.task_id import same_task_id
from stardag.target.serialize import get_serializer

if TYPE_CHECKING:
    from stardag.registry import RegistryABC

_run_error_msg = "AliasTask does not implement run(), it can only be used to reference another task's output."


_DEPRECATION_WARNED = False


def _warn_deprecated(stacklevel: int) -> None:
    """Warn that ``AliasTask`` is deprecated, once per process, pointing at
    the caller's code (``stacklevel`` counts from this function)."""
    global _DEPRECATION_WARNED
    if _DEPRECATION_WARNED:
        return
    _DEPRECATION_WARNED = True
    warnings.warn(
        "AliasTask is deprecated: use MyTask.ref(task_id, instance_id=...) "
        "(see 'stardag tasks ref <task-id>'), which is typed and hydrated from "
        "the registry at build start; or, if MyTask's class is gone, a "
        "subclass of sd.CompletedTaskReferenceABC.",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


class AliasedMetadata(BaseModel):
    """Metadata for an aliased task."""

    id: UUID
    uri: str
    body: dict[str, Any] | None = None

    @classmethod
    def from_task(cls, task: Task[Any]) -> "AliasedMetadata":
        """Create AliasedMetadata from a given task."""
        return cls(
            id=task.id,
            uri=task.target().uri,
            body=task.model_dump(),  # Optional
        )


class AliasTask(Task[LoadedT], Generic[LoadedT]):
    """A task that acts as an alias to another task's output.

    .. deprecated::
        Use :meth:`Task.ref <stardag.Task.ref>` instead:
        ``MyTask.ref(task_id, instance_id=...)`` is typed, needs no pickled
        loaded type, and is hydrated from the registry at build start, so
        the registry stores the real task body. When the referenced task's
        class is gone (the case this class was meant for), subclass
        :class:`~stardag.CompletedTaskReferenceABC` instead: it needs only
        the task id and a way to check, and optionally load, the output.
        ``AliasTask`` emits a ``DeprecationWarning`` when constructed and
        will be removed in a future release.

    The purpose of `AliasTask` is to reference the output of another task that has been
    completed but can no longer be directly instantiated, for example due to breaking
    changes to the task's parameters. As long as the *loaded* type is still the same,
    an `AliasTask` can be used in its place. Critically, the aliased task's ID will be
    the same as the original task's ID, so downstream tasks depending on it will also
    have the same IDs. It is the responsibility of the user to ensure that the aliased
    task's output is compatible with the expected loaded type and the task ID. This is
    typically achieved by loading the `AliasTask` from the Stardag APIRegistry, which
    stores the necessary metadata.

    An alias task can also be used to explicitly require a task to be completed and not
    updated by code changes, but still maintian a reference to the upstream task (and
    DAG) that produced the data.

    Example:

    ```python fixture:default_in_memory_fs_target
    import stardag as sd

    class OriginalTask(sd.Task[int]):
        def run(self):
            self.target().save(42)

    original_task = OriginalTask()
    original_task.run()

    alias_task = sd.AliasTask[int](aliased=sd.AliasedMetadata.from_task(original_task))
    assert alias_task.aliased.id == original_task.id
    assert alias_task.complete()


    class DownstreamTask(sd.Task[int]):
        loads_int: sd.TaskLoads[int]
        def run(self):
            self._save(self.loads_int.load() + 1)


    downstream_task = DownstreamTask(loads_int=original_task)
    downstream_task_with_alias = DownstreamTask(loads_int=alias_task)
    assert downstream_task.id == downstream_task_with_alias.id
    """

    # No ``StardagField`` annotation: the field *does* determine the id,
    # through the ``id`` and ``_hash_mode_finalize`` overrides below.
    aliased: AliasedMetadata

    @classmethod
    def from_registry(
        cls,
        id: UUID | str,
        registry: Union["RegistryABC", None] = None,
        *,
        instance_id: UUID | str | None = None,
    ) -> "AliasTask[LoadedT]":
        """Create an AliasTask by loading metadata from the Stardag APIRegistry.

        Args:
            id: The UUID (or string representation) of the task to alias.
            registry: An optional registry instance to use for loading metadata. If not
                provided, the default registry from `registry_provider` will be used.
            instance_id: The instance whose body to record. Defaults to the
                newest.
        Returns:
            An AliasTask instance referencing the specified task.
        """
        _warn_deprecated(stacklevel=3)
        if isinstance(id, str):
            id = UUID(id)

        if registry is None:
            # Avoid circular import:
            from stardag.registry import registry_provider  # noqa: F401

            registry = registry_provider.get()

        info = registry.task_get(str(id))
        if info.output_uri is None:
            raise ValueError(
                f"Cannot create AliasTask for task {id} without a FileSystemTarget "
                "output."
            )

        body = info.body
        if instance_id is not None:
            instance = registry.task_instance_get(instance_id, task_id=str(id))
            if instance.task_id is not None and not same_task_id(instance.task_id, id):
                raise ValueError(
                    f"Instance {instance_id} belongs to task {instance.task_id}, "
                    f"not to task {id}."
                )
            body = instance.body

        return cls(
            aliased=AliasedMetadata(
                id=UUID(info.task_id),
                uri=info.output_uri,
                body=body,
            )
        )

    def __init__(self, **data: Any) -> None:
        # Warned on construction in user code only (see below: validating
        # a stored body never reaches this), so a worker never warns.
        _warn_deprecated(stacklevel=3)
        super().__init__(**data)

    # Tell pydantic this is not a custom ``__init__``: validation would
    # otherwise route through it (and warn) for every stored body too.
    __init__.__pydantic_base_init__ = True  # type: ignore[attr-defined]

    @model_validator(mode="after")
    def _validate_specifies_generic_loads_type(self) -> "AliasTask[LoadedT]":
        """Ensure that the generic LoadedT type parameter is specified."""
        orig_class = getattr(self, "__orig_class__", None)
        assert orig_class is not None
        loaded_type_arg = get_args(orig_class)[0]
        if loaded_type_arg is LoadedT:
            raise TypeError(
                "AliasTask must be instantiated with a specific loaded type, e.g., "
                "`AliasTask[int](...)`, or. `AliasTask[int].from_registry(...)`."
            )
        return self

    def run(self):
        raise NotImplementedError(_run_error_msg)

    def run_aio(self):
        raise NotImplementedError(_run_error_msg)

    @property
    def _relpath(self) -> str:
        """Override to customize the relative path of the task output.

        When a fully qualified URI is provided, the `get_file_target` or
        `get_directory_target` functions ignores target roots.
        """
        return self.aliased.uri

    @cached_property
    def id(self) -> UUID:
        return self.aliased.id

    def _hash_mode_finalize(self, data: dict[str, Any], info: SerializationInfo) -> Any:
        """Make hash mode serialization of tasks a container of just their ID."""
        # NOTE: UUID is stringified to match serialization mode "json"
        return {"id": str(self.id)}

    # Override pydantic serialization for this model to use `aliased_body` if provided,
    # with extra ID and URI fields
    def _serialize_extra(self, data: Any, info: SerializationInfo[Any | None]):
        data = self.aliased.body or {}
        return {
            "__aliased": {
                "id": str(self.aliased.id),
                "uri": self.aliased.uri,
                "loads_type": base64.b64encode(
                    pickle_dumps(self._get_loads_type())
                ).decode("ascii"),
            },
            **data,
        }

    # Override validation to extract ID and URI from aliased body, and put the rest in _body
    @classmethod
    def _before_validate(cls, payload: Any, info: ValidationInfo) -> Any:
        if not isinstance(payload, dict):
            return payload

        aliased = payload.pop("__aliased", None)
        if aliased is not None:
            return {
                "aliased": AliasedMetadata(
                    id=UUID(aliased["id"]),
                    uri=aliased["uri"],
                    body=payload,
                )
            }

        return payload

    @property
    def serializer(self):
        """The serializer used for this task's output."""
        loaded_t = self._get_loads_type()
        return get_serializer(loaded_t)

    def _get_loads_type(self) -> Type[LoadedT]:
        """Get the LoadedT type parameter of this AliasTask."""
        orig_class = getattr(self, "__orig_class__", None)
        assert orig_class is not None
        args = get_args(orig_class)
        assert len(args) == 1
        loaded_t = args[0]
        return loaded_t
