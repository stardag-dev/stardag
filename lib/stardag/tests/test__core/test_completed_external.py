"""Completed external tasks (``sd.CompletedExternalTaskABC``): the id comes
from the parameters, the task is never run, ``complete()`` raises when the
asset is missing, and the body round-trips like any task's."""

from __future__ import annotations

import pickle

import pytest

import stardag as sd
from stardag.build._registration import registration_item

sd.auto_namespace(__name__)

#: Stands in for a store another system writes, keyed by URI.
ASSETS: dict[str, int] = {}


class Asset(sd.CompletedExternalTaskABC, sd.LoadableTask[int]):
    uri: str

    def _complete(self) -> bool:
        return self.uri in ASSETS

    def load(self) -> int:
        return ASSETS[self.uri]


class AsyncAsset(sd.CompletedExternalTaskABC):
    """Only ``_complete_aio``; not loadable."""

    uri: str

    async def _complete_aio(self) -> bool:
        return self.uri in ASSETS


class Downstream(sd.Task[int]):
    upstream: sd.TaskLoads[int]

    def requires(self):
        return self.upstream

    def run(self) -> None:
        self._save(self.upstream.load() + 1)


@pytest.fixture(autouse=True)
def _assets():
    ASSETS.clear()
    yield
    ASSETS.clear()


class TestIdentity:
    def test_the_same_parameters_give_the_same_id(self):
        assert Asset(uri="s3://b/a").id == Asset(uri="s3://b/a").id

    def test_different_parameters_give_different_ids(self):
        assert Asset(uri="s3://b/a").id != Asset(uri="s3://b/b").id

    def test_the_hash_mode_dump_is_the_usual_one(self):
        task = Asset(uri="s3://b/a")
        dump = task.model_dump(mode="json", context={"mode": "hash"})
        assert dump == {"id": str(task.id)}
        assert "task_id" not in task.instance_body()

    def test_it_registers_as_an_ordinary_task(self):
        from datetime import datetime, timezone

        item = registration_item(
            Asset(uri="s3://b/a"),
            declared_upstreams=[],
            observed_complete=True,
            observed_at=datetime.now(timezone.utc),
        )
        assert "is_reference" not in item.wire()


class TestBehaviour:
    def test_complete_is_true_when_the_asset_exists(self):
        ASSETS["u"] = 1
        assert Asset(uri="u").complete() is True

    def test_complete_raises_when_the_asset_is_missing(self):
        task = Asset(uri="u")
        with pytest.raises(sd.ExternalTaskIncompleteError) as excinfo:
            task.complete()
        assert (excinfo.value.task_class, excinfo.value.task_id) == (
            "Asset",
            str(task.id),
        )

    async def test_complete_aio_delegates_both_ways(self):
        ASSETS["u"] = 1
        assert await Asset(uri="u").complete_aio() is True
        assert await AsyncAsset(uri="u").complete_aio() is True
        with pytest.raises(sd.ExternalTaskIncompleteError):
            await AsyncAsset(uri="missing").complete_aio()

    def test_sync_complete_runs_an_async_only_check(self):
        ASSETS["u"] = 1
        assert AsyncAsset(uri="u").complete() is True
        with pytest.raises(sd.ExternalTaskIncompleteError):
            AsyncAsset(uri="missing").complete()

    async def test_it_is_not_runnable(self):
        task = Asset(uri="u")
        assert task.requires() is None
        with pytest.raises(sd.TaskNotRunnableError) as excinfo:
            task.run()
        assert excinfo.value.task_id == str(task.id)
        with pytest.raises(sd.TaskNotRunnableError):
            await task.run_aio()

    def test_a_class_implementing_no_check_is_refused_at_construction(self):
        class NoCheck(sd.CompletedExternalTaskABC):
            uri: str

        with pytest.raises(TypeError, match="_complete"):
            NoCheck(uri="u")

    def test_another_task_class_listed_first_is_refused(self):
        class Shadowed(sd.Task[int], sd.CompletedExternalTaskABC):  # type: ignore[misc]
            uri: str

            def _complete(self) -> bool:
                return False

        with pytest.raises(TypeError, match="CompletedExternalTaskABC.complete"):
            Shadowed(uri="u")

    def test_the_abc_itself_cannot_be_constructed(self):
        with pytest.raises(TypeError):
            sd.CompletedExternalTaskABC()  # type: ignore[abstract]

    def test_the_errors_pickle(self):
        error = sd.ExternalTaskIncompleteError("Asset", "abc")
        again = pickle.loads(pickle.dumps(error))
        assert (again.task_class, again.task_id) == ("Asset", "abc")
        assert str(again) == str(error)


class TestRoundTrips:
    def test_a_nested_external_task_rehydrates_from_the_body(self):
        ASSETS["u"] = 5
        downstream = Downstream(upstream=Asset(uri="u"))
        again = sd.task_from_body(
            downstream.instance_body(), expected_task_id=downstream.id
        )
        assert again == downstream
        assert isinstance(again, Downstream)
        assert type(again.upstream) is Asset
        assert again.upstream.load() == 5

    def test_it_rehydrates_as_a_root(self):
        task = Asset(uri="u")
        again = sd.task_from_body(task.instance_body(), expected_task_id=task.id)
        assert again == task

    def test_serialization_is_a_fixed_point_and_it_pickles(self):
        downstream = Downstream(upstream=Asset(uri="u"))
        sd.check_serialization_stability(downstream)
        assert pickle.loads(pickle.dumps(downstream)) == downstream
