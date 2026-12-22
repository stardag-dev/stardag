"""Completed task references (``sd.CompletedTaskReferenceABC``): the id, the
instance body, rehydration and pickling, and what a reference refuses."""

from __future__ import annotations

import pickle
import typing
from uuid import UUID, uuid4

import pytest

import stardag as sd
from stardag.target import InMemoryFileTarget
from stardag.target.serialize import get_serializer

sd.auto_namespace(__name__)

Target = typing.Type[InMemoryFileTarget]

#: Stands in for a database table, keyed by row key.
ROWS: dict[str, dict[str, int]] = {}


class Produced(sd.Task[int]):
    """The task a reference stands in for."""

    value: int

    def run(self) -> None:
        self._save(self.value)


class ProducedReference(sd.CompletedTaskReferenceABC, sd.LoadableTask[int]):
    """A reference to a ``Produced`` output, without the ``Produced`` class:
    reads its target by URI."""

    uri: str

    def complete(self) -> bool:
        return sd.get_file_target(self.uri).exists()

    def load(self) -> int:
        return get_serializer(int).load(sd.get_file_target(self.uri))


class RowExists(sd.CompletedTaskReferenceABC, sd.LoadableTask[dict[str, int]]):
    """A built task's output kept as a row in a table (not a file), checked
    and loaded in memory."""

    key: str

    def complete(self) -> bool:
        return self.key in ROWS

    def load(self) -> dict[str, int]:
        return ROWS[self.key]


class AsyncRowExists(sd.CompletedTaskReferenceABC):
    """Only ``complete_aio``; not loadable."""

    key: str

    async def complete_aio(self) -> bool:
        return self.key in ROWS


class Downstream(sd.Task[int]):
    upstream: sd.TaskLoads[int]

    def requires(self):
        return self.upstream

    def run(self) -> None:
        self._save(self.upstream.load() + 1)


class UsesRow(sd.Task[int]):
    row: sd.TaskLoads[dict[str, int]]
    factor: int = 1

    def requires(self):
        return self.row

    def run(self) -> None:
        self._save(self.row.load()["n"] * self.factor)


class HoldsAny(sd.Task[str]):
    """Holds a reference in a plain polymorphic field."""

    dep: sd.SubClass[sd.BaseTask]

    def requires(self):
        return self.dep

    def run(self) -> None:
        self._save("ok")


@pytest.fixture(autouse=True)
def _rows():
    ROWS.clear()
    yield
    ROWS.clear()


class TestIdentity:
    def test_the_id_is_the_task_id(self):
        task_id = uuid4()
        ref = RowExists(task_id=task_id, key="k")
        assert ref.id == task_id

    def test_a_downstream_has_the_same_id_with_the_reference_or_the_real_task(
        self, default_in_memory_fs_target: Target
    ):
        real = Produced(value=3)
        ref = ProducedReference(task_id=real.id, uri=real.target().uri)
        assert Downstream(upstream=ref).id == Downstream(upstream=real).id

    def test_the_hash_mode_dump_is_the_id_only(self):
        task_id = uuid4()
        ref = RowExists(task_id=task_id, key="k", description="a row")
        dump = ref.model_dump(mode="json", context={"mode": "hash"})
        assert dump == {"id": str(task_id)}

    def test_no_other_field_changes_the_id(self):
        task_id = uuid4()
        a = RowExists(task_id=task_id, key="a", description="one")
        b = RowExists(task_id=task_id, key="b", description="two")
        assert a.id == b.id
        assert UsesRow(row=a).id == UsesRow(row=b).id
        # ... but they are different instances.
        assert a.instance_hash != b.instance_hash

    def test_the_body_is_the_full_fields_and_the_class(self):
        task_id = uuid4()
        ref = RowExists(task_id=task_id, key="k", description="a row")
        body = ref.instance_body()
        assert body["__name"] == "RowExists"
        assert body["__namespace"] == __name__
        assert body["task_id"] == str(task_id)
        assert body["key"] == "k"
        assert body["description"] == "a row"


class TestBehaviour:
    def test_a_non_file_target_with_custom_complete_and_load(self):
        ref = RowExists(task_id=uuid4(), key="users/1")
        assert not ref.complete()
        ROWS["users/1"] = {"n": 7}
        assert ref.complete()
        assert ref.load() == {"n": 7}

    async def test_complete_and_complete_aio_delegate(self):
        ref = RowExists(task_id=uuid4(), key="k")
        aio_ref = AsyncRowExists(task_id=uuid4(), key="k")
        ROWS["k"] = {"n": 1}
        assert await ref.complete_aio()
        assert await aio_ref.complete_aio()

    def test_sync_complete_runs_an_async_only_implementation(self):
        ROWS["k"] = {"n": 1}
        assert AsyncRowExists(task_id=uuid4(), key="k").complete()

    def test_it_has_no_upstreams(self):
        assert RowExists(task_id=uuid4(), key="k").requires() is None

    async def test_running_it_raises(self):
        ref = RowExists(task_id=uuid4(), key="k")
        with pytest.raises(sd.TaskNotRunnableError) as excinfo:
            ref.run()
        assert excinfo.value.task_class == "RowExists"
        assert excinfo.value.task_id == str(ref.task_id)
        with pytest.raises(sd.TaskNotRunnableError):
            await ref.run_aio()

    def test_the_run_error_pickles(self):
        error = sd.TaskNotRunnableError("RowExists", "abc")
        again = pickle.loads(pickle.dumps(error))
        assert (again.task_class, again.task_id) == ("RowExists", "abc")
        assert str(again) == str(error)

    def test_a_class_implementing_no_complete_is_refused_at_construction(self):
        class NoComplete(sd.CompletedTaskReferenceABC):
            pass

        with pytest.raises(TypeError, match="complete"):
            NoComplete(task_id=uuid4())

    def test_the_abc_itself_cannot_be_constructed(self):
        with pytest.raises(TypeError):
            sd.CompletedTaskReferenceABC(task_id=uuid4())  # type: ignore[abstract]

    def test_it_fits_a_plain_polymorphic_task_field(self):
        ref = AsyncRowExists(task_id=uuid4(), key="k")
        assert HoldsAny(dep=ref).dep is ref


class TestRoundTrips:
    def test_a_nested_reference_rehydrates_from_the_body(self):
        ROWS["k"] = {"n": 5}
        ref = RowExists(task_id=uuid4(), key="k", description="d")
        downstream = UsesRow(row=ref, factor=2)
        again = sd.task_from_body(
            downstream.instance_body(), expected_task_id=downstream.id
        )
        assert again == downstream
        assert isinstance(again, UsesRow)
        assert type(again.row) is RowExists
        assert again.row == ref
        assert again.row.load() == {"n": 5}

    def test_a_reference_rehydrates_as_a_root(self):
        ref = RowExists(task_id=uuid4(), key="k")
        again = sd.task_from_body(ref.instance_body(), expected_task_id=ref.id)
        assert again == ref
        assert again.id == ref.id

    def test_serialization_is_a_fixed_point(self):
        ref = RowExists(task_id=uuid4(), key="k", description="d")
        sd.check_serialization_stability(UsesRow(row=ref))

    def test_pickle_round_trip(self):
        ref = RowExists(task_id=uuid4(), key="k", description="d")
        downstream = UsesRow(row=ref)
        again = pickle.loads(pickle.dumps(downstream))
        assert again == downstream
        assert again.id == downstream.id
        assert isinstance(again.row, RowExists)
        assert again.row.id == ref.task_id

    def test_task_id_accepts_a_string(self):
        task_id = uuid4()
        ref = RowExists(task_id=str(task_id), key="k")  # type: ignore[arg-type]
        assert ref.id == UUID(str(task_id))
