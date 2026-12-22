"""Completed task references (``api-pg`` tier).

A completed task reference states an already built task by its id, from a
class other than the task's own: the task's class is gone or no longer
validates its stored body. It registers as an instance of the
referenced completion with ``is_reference``. Written from design.md,
"Registration" and "The runnable rule":

- the item must be observed complete and declare no upstreams (400
  ``reference_item_invalid``);
- it never takes part in the task identity comparison; a task row it
  creates is ``identity_provisional`` until a real item overwrites it;
- it lands expanded with no edges, is never a discovery job and never
  runnable, is listed ``blocked`` (``reference_incomplete``) while its
  task is not COMPLETED, and a claim on it is 409 ``reference_not_runnable``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from stardag_api.schemas_v2 import RegistrationItem
from stardag_api.services import plan_reads, reads, registration
from stardag_api.services.errors import BadRequest, Conflict
from stardag_api.services.frontier import REFERENCE_INCOMPLETE
from stardag_api.services.registration_chunk import _sorted_items, register_items
from stardag_api.services.registration_tasks import insert_tasks
from stardag_api.services.transitions import Transition
from tests.v2_support import ENV, Harness, item, observed, task_ids, utcnow


@pytest.fixture
def h(session_factory) -> Harness:
    return Harness(session_factory)


def reference(
    target: RegistrationItem, cls: str = "Ref", *, output_uri: str | None = None
) -> RegistrationItem:
    """A completed task reference to ``target``'s completion, from class
    ``cls``: the referenced id, the reference class's identity, its own
    body (and so its own instance hash), no upstreams, observed complete."""
    body = {"__namespace": "refs", "__name": cls, "task_id": target.task_id}
    return RegistrationItem(
        task_id=target.task_id,
        task_namespace="refs",
        task_name=cls,
        version=None,
        output_uri=output_uri,
        instance_hash=hashlib.sha256(
            json.dumps(body, sort_keys=True).encode()
        ).hexdigest(),
        body=body,
        declared_upstreams=[],
        observed_complete=True,
        observed_at=utcnow(),
        is_reference=True,
    )


def identity(row) -> tuple:
    return (row["task_namespace"], row["task_name"], row["version"], row["output_uri"])


def own_identity(it: RegistrationItem) -> tuple:
    return (it.task_namespace, it.task_name, it.version, it.output_uri)


async def referencing_build(
    h: Harness,
    ref: RegistrationItem,
    name: str = "Down",
    *,
    allow_reference_completion: bool = False,
):
    """A build whose root depends on ``ref``; returns (build, plan, down)."""
    down = item(name, upstreams=[ref])
    build, plan = await h.planned(
        [down], [ref, down], allow_reference_completion=allow_reference_completion
    )
    return build, plan, down


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "update",
    [
        {"observed_complete": False},
        {"declared_upstreams": None},
        {"declared_upstreams": ["0" * 64]},
    ],
    ids=["not-observed-complete", "unexpanded", "with-upstreams"],
)
async def test_reference_item_must_be_complete_and_edgeless(h: Harness, update):
    """A reference states a done task and nothing about its structure."""
    ref = reference(item("X")).model_copy(update=update)
    _, plan = await h.planned([item("R")])
    with pytest.raises(BadRequest) as exc:
        await h.register(plan.id, [ref])
    assert exc.value.code == "reference_item_invalid"
    assert await h.task_count(ref) == 0


# --------------------------------------------------------------------------
# Task identity: provisional, overwritten, never conflicting
# --------------------------------------------------------------------------


async def test_reference_before_real_is_provisional_then_overwritten(h: Harness):
    """A task built but never registered in this environment: the reference
    creates the row with its own identity, provisional, and COMPLETED (it
    was observed complete). A later real registration overwrites the
    identity and clears the flag."""
    x = item("X", output_uri="s3://bucket/x")
    ref = reference(x)
    build, plan, down = await referencing_build(h, ref)

    task = await h.task(x)
    assert task["identity_provisional"] is True
    assert identity(task) == own_identity(ref)
    assert task["status"] == "completed"
    instance = await h.instance(plan.deployment_id, ref)
    assert instance is not None
    assert instance["is_reference"] is True
    assert instance["expanded_at"] is not None
    assert await h.edges(plan.deployment_id) == {
        (down.instance_hash, ref.instance_hash)
    }

    # The downstream runs against the referenced completion.
    frontier = await h.frontier(build)
    assert task_ids(frontier.runnable) == {down.task_id}
    assert not frontier.blocked

    _, other = await h.planned([x], [observed(x, True)])
    task = await h.task(x)
    assert task["identity_provisional"] is False
    assert identity(task) == own_identity(x)
    real = await h.instance(other.deployment_id, x)
    assert real is not None and real["is_reference"] is False


async def test_real_before_reference_keeps_the_real_identity(h: Harness):
    """A reference to a registered task never conflicts with its identity,
    and changes nothing about it."""
    x = item("X")
    await h.planned([x], [observed(x, True)])
    await referencing_build(h, reference(x, output_uri="s3://elsewhere"))
    task = await h.task(x)
    assert task["identity_provisional"] is False
    assert identity(task) == own_identity(x)


async def test_references_of_different_classes_never_conflict(h: Harness):
    """Two reference classes for one id: the first one's identity stays
    provisional; the real registration replaces it."""
    x = item("X")
    first, second = reference(x, "RefA"), reference(x, "RefB")
    await referencing_build(h, first, "DownA")
    await referencing_build(h, second, "DownB")
    task = await h.task(x)
    assert task["identity_provisional"] is True
    assert identity(task) == own_identity(first)

    await h.planned([x], [observed(x, True)])
    task = await h.task(x)
    assert (task["identity_provisional"], identity(task)) == (False, own_identity(x))


async def test_real_identity_conflicts_stay_after_the_overwrite(h: Harness):
    """Once a real item has set the identity, another real class is 409
    ``task_identity_conflict``, exactly as without references."""
    x = item("X")
    await referencing_build(h, reference(x))
    await h.planned([x], [observed(x, True)])
    moved = x.model_copy(update={"output_uri": "memory://elsewhere"})
    with pytest.raises(Conflict) as exc:
        await h.planned([moved], [observed(moved, True)])
    assert exc.value.code == "task_identity_conflict"
    assert identity(await h.task(x)) == own_identity(x)


async def test_reference_and_real_in_one_chunk_identity(session_factory):
    """In one chunk the real item defines the identity, wherever it comes in
    the chunk's order, and references (of any class) are not compared with
    it or with each other."""
    x = item("X")
    a, b = reference(x, "RefA"), reference(x, "RefB")
    for chunk_items, expected, provisional in [
        ([a, x, b], own_identity(x), False),
        ([x, a, b], own_identity(x), False),
        ([a, b, x], own_identity(x), False),
        (_sorted_items([a, b]), None, True),
    ]:
        async with session_factory() as s:
            await insert_tasks(s, ENV, chunk_items, now=utcnow())
            row = (
                (
                    await s.execute(
                        text("SELECT * FROM task WHERE task_id = :t"),
                        {"t": x.task_id},
                    )
                )
                .mappings()
                .one()
            )
            await s.rollback()
        assert row["identity_provisional"] is provisional
        first_ref = next(i for i in chunk_items if i.is_reference)
        assert identity(row) == (expected or own_identity(first_ref))


async def test_reference_and_real_in_one_plan_real_is_the_member(
    h: Harness, session_factory
):
    """A plan holds one member per completion, but a reference beside the
    task itself is no conflict: in one chunk the real instance is admitted,
    the reference is accepted and shadowed (never a member), the seal's
    closure check passes, and the plan graph draws the downstream's edge to
    the reference as an edge to the member."""
    x = item("X")
    ref = reference(x)
    down = item("Down", upstreams=[ref, x])
    build, plan = await h.planned([down])
    await h.register(plan.id, [ref, x, down])
    members = await h.members(plan.id)
    assert members[x.task_id]["instance_hash"] == x.instance_hash
    ref_row = await h.instance(plan.deployment_id, ref)
    assert ref_row is not None and ref_row["is_reference"] is True
    sealed = await h.seal(plan.id)
    assert sealed.sealed_at is not None
    assert (await h.build(build))["status"] == "running"
    async with session_factory() as s:
        graph = await plan_reads.plan_graph(s, ENV, plan.id)
    by_instance = {m.instance_id: m.task_id for m in graph.members}
    assert {
        (by_instance[e.downstream_instance_id], by_instance[e.upstream_instance_id])
        for e in graph.edges
    } == {(down.task_id, x.task_id)}


async def test_racing_real_registrations_over_a_provisional_row(
    h: Harness, session_factory
):
    """Two real chunks of different classes meet one provisional row: the
    first to write wins, the other waits on the row lock, re-reads the
    committed identity, and is 409 ``task_identity_conflict``."""
    x = item("X")
    await referencing_build(h, reference(x))
    other = x.model_copy(update={"output_uri": "memory://elsewhere"})

    _, plan_a = await h.planned([item("RA")])
    _, plan_b = await h.planned([item("RB")])
    async with session_factory() as s1:
        plan = await registration.get_plan(s1, ENV, plan_a.id)
        await register_items(
            s1, ENV, plan, [observed(x, True)], as_roots=False, now=utcnow()
        )
        pending = asyncio.ensure_future(h.register(plan_b.id, [observed(other, True)]))
        assert await h.blocked_or_done(pending)
        await s1.commit()
    with pytest.raises(Conflict) as exc:
        await pending
    assert exc.value.code == "task_identity_conflict"
    task = await h.task(x)
    assert (task["identity_provisional"], identity(task)) == (False, own_identity(x))


async def test_reference_instance_cannot_turn_into_a_real_one(h: Harness):
    """One ``(scope, instance_hash)`` is a reference or not, for good: the
    same item re-sent without the flag is 409 ``instance_reference_conflict``
    (its own code: the body is the same, only the flag differs)."""
    ref = reference(item("X"))
    _, plan, _ = await referencing_build(h, ref)
    flipped = ref.model_copy(update={"is_reference": False})
    with pytest.raises(Conflict) as exc:
        await h.register(plan.id, [flipped])
    assert exc.value.code == "instance_reference_conflict"


# --------------------------------------------------------------------------
# A reference's observation: completes a provisional task only, by default
# --------------------------------------------------------------------------


async def test_reference_completes_a_provisional_task(h: Harness):
    """No real class has registered the id: the reference's observation is
    the only word on it, and completes the task."""
    x = item("X")
    build, _, down = await referencing_build(h, reference(x))
    task = await h.task(x)
    assert (task["identity_provisional"], task["status"]) == (True, "completed")
    assert [e["type"] for e in await h.events(x, types=["task_observed_complete"])]
    assert task_ids((await h.frontier(build)).runnable) == {down.task_id}


async def test_reference_does_not_complete_a_real_task(h: Harness):
    """A task its own class has registered, not COMPLETED: the reference's
    observation is a no-op, and the reference member is blocked."""
    x = item("X")
    await h.planned([x], [observed(x, False)])
    ref = reference(x)
    build, _, _ = await referencing_build(h, ref)
    assert (await h.task(x))["status"] == "pending"
    assert not await h.events(x, types=["task_observed_complete"])
    frontier = await h.frontier(build)
    assert task_ids(frontier.blocked) == {x.task_id}
    assert frontier.blocked[0].reason == REFERENCE_INCOMPLETE
    assert not frontier.runnable


async def test_reference_completes_a_real_task_when_the_build_opts_in(h: Harness):
    """``allow_reference_completion`` on the build: the reference's
    observation applies like any observation, also on a real task."""
    x = item("X")
    await h.planned([x], [observed(x, False)])
    build, _, down = await referencing_build(
        h, reference(x), allow_reference_completion=True
    )
    task = await h.task(x)
    assert (task["identity_provisional"], task["status"]) == (False, "completed")
    frontier = await h.frontier(build)
    assert task_ids(frontier.runnable) == {down.task_id}
    assert not frontier.blocked


async def test_reference_does_not_overrule_an_invalidation(h: Harness):
    """The review's scenario: a reference completed X while it was
    provisional; X's own class then registers it and observes its target
    gone. A later observation re-sent by the reference leaves X invalidated
    (its build is blocked), so nothing downstream of the real class runs
    against a missing output."""
    x = item("X")
    ref = reference(x)
    build, plan, _ = await referencing_build(h, ref)
    assert (await h.task(x))["status"] == "completed"

    await h.planned([x], [observed(x, False)])
    task = await h.task(x)
    assert (task["identity_provisional"], task["status"]) == (False, "pending")

    await h.register(plan.id, [observed(ref, True)])
    assert (await h.task(x))["status"] == "pending"
    assert task_ids((await h.frontier(build)).blocked) == {x.task_id}


# --------------------------------------------------------------------------
# Never scheduled
# --------------------------------------------------------------------------


async def test_invalidated_reference_is_blocked_never_run(h: Harness):
    """Invalidating the real task does not make the reference member a
    discovery job or runnable: it is listed ``blocked``
    (``reference_incomplete``), its downstream waits, and a claim on it is
    409 ``reference_not_runnable``. Once the task is completed again the
    downstream is runnable."""
    x = item("X")
    ref = reference(x)
    build, plan, down = await referencing_build(h, ref)

    # Another build observes the target gone: X is PENDING again.
    _, other = await h.planned([x], [observed(x, False)])
    assert (await h.task(x))["status"] == "pending"

    frontier = await h.frontier(build)
    assert not frontier.discovery_jobs
    assert not frontier.runnable
    assert task_ids(frontier.blocked) == {x.task_id}
    assert frontier.blocked[0].reason == REFERENCE_INCOMPLETE
    assert frontier.blocked[0].instance_hash == ref.instance_hash
    assert not frontier.plan_complete

    with pytest.raises(Conflict) as exc:
        await h.start(plan.id, ref)
    assert exc.value.code == "reference_not_runnable"

    # The task's own build runs it; the reference member is then done.
    await h.run(other.id, x)
    frontier = await h.frontier(build)
    assert not frontier.blocked
    assert task_ids(frontier.runnable) == {down.task_id}


async def test_reference_member_on_a_live_claim_is_running(h: Harness):
    """While another build holds a live claim on the referenced task, the
    reference member reads as running (whoever holds it), not blocked."""
    x = item("X")
    ref = reference(x)
    build, _, _ = await referencing_build(h, ref)
    _, other = await h.planned([x], [observed(x, False)])
    await h.start(other.id, x)
    frontier = await h.frontier(build)
    assert task_ids(frontier.running) == {x.task_id}
    assert not frontier.blocked and not frontier.runnable


async def test_claim_on_a_reference_is_refused_whatever_the_status(h: Harness):
    """``reference_not_runnable`` is decided before every status exit: on a
    COMPLETED task, on one another build holds a live claim on, and for the
    holder's own execution id (no retry of a granted start to honour)."""
    x = item("X")
    ref = reference(x)
    _, plan, _ = await referencing_build(h, ref)
    assert (await h.task(x))["status"] == "completed"
    with pytest.raises(Conflict) as exc:
        await h.start(plan.id, ref)
    assert exc.value.code == "reference_not_runnable"

    _, other = await h.planned([x], [observed(x, False)])
    holder = await h.start(other.id, x)
    for execution_id in (None, holder):
        with pytest.raises(Conflict) as exc:
            await h.start(plan.id, ref, execution_id)
        assert exc.value.code == "reference_not_runnable"
    assert (await h.task(x))["execution_id"] == holder


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


async def test_reads_expose_the_flags(h: Harness, session_factory):
    x = item("X")
    ref = reference(x)
    _, plan, down = await referencing_build(h, ref)
    async with session_factory() as s:
        task = await reads.get_task(s, ENV, x.task_id)
        assert task.identity_provisional is True
        assert [i.is_reference for i in task.instances] == [True]
        instance = await reads.get_instance(s, ENV, task.instances[0].id)
        assert instance.is_reference is True
        graph = await plan_reads.plan_graph(s, ENV, plan.id)
        flags = {m.task_id: m.is_reference for m in graph.members}
        assert flags == {x.task_id: True, down.task_id: False}
        assert (
            await reads.get_task(s, ENV, down.task_id)
        ).identity_provisional is False


async def test_build_flag_on_the_wire(client):
    """``allow_reference_completion`` is accepted at build creation, stored,
    served on build reads, and false by default; a re-delivered create with
    the other value is 409 ``build_id_conflict``."""
    root = item("Root")
    build_id = str(uuid4())
    body = {"id": build_id, "root_task_ids": [root.task_id]}
    response = await client.post(
        "/api/v2/builds", json={**body, "allow_reference_completion": True}
    )
    assert response.status_code in (200, 201), response.text
    assert response.json()["allow_reference_completion"] is True
    response = await client.get(f"/api/v2/builds/{build_id}")
    assert response.json()["allow_reference_completion"] is True
    response = await client.post("/api/v2/builds", json=body)
    assert response.status_code == 409, response.text
    response = await client.post(
        "/api/v2/builds", json={"root_task_ids": [root.task_id]}
    )
    assert response.json()["allow_reference_completion"] is False


async def test_reference_route_shapes(client, h: Harness):
    """The wire: ``is_reference`` is accepted on an item and served on task
    and instance reads, ``identity_provisional`` on task reads, ``blocked``
    on the frontier."""
    x = item("X")
    ref = reference(x)
    build, _, _ = await referencing_build(h, ref)
    response = await client.get(f"/api/v2/tasks/{x.task_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["identity_provisional"] is True
    assert body["instances"][0]["is_reference"] is True
    response = await client.get(f"/api/v2/builds/{build}/frontier")
    assert response.status_code == 200, response.text
    assert response.json()["blocked"] == []

    # Invalidated by the task's own build: one blocked entry, on the wire.
    await h.planned([x], [observed(x, False)])
    response = await client.get(f"/api/v2/builds/{build}/frontier")
    assert response.status_code == 200, response.text
    (blocked,) = response.json()["blocked"]
    assert set(blocked) == {
        "task_id",
        "instance_id",
        "instance_hash",
        "status",
        "is_root",
        "body",
        "reason",
    }
    assert blocked["task_id"] == x.task_id
    assert blocked["instance_hash"] == ref.instance_hash
    assert blocked["status"] == "pending"
    assert blocked["is_root"] is False
    assert blocked["body"] == ref.body
    assert blocked["reason"] == "reference_incomplete"


async def test_task_reads_list_references_after_real_instances(
    h: Harness, session_factory
):
    """A reader taking the first (newest) instance as the task's own must
    get a real one: references come after every real instance, however new,
    and stay listed."""
    x = item("X")
    await h.planned([x], [observed(x, True)])
    ref = reference(x)
    await referencing_build(h, ref)  # newer than the real instance
    async with session_factory() as s:
        task = await reads.get_task(s, ENV, x.task_id)
    assert [i.instance_hash for i in task.instances] == [
        x.instance_hash,
        ref.instance_hash,
    ]
    assert [i.is_reference for i in task.instances] == [False, True]


# --------------------------------------------------------------------------
# Through /yield
# --------------------------------------------------------------------------


async def test_reference_in_a_yield(h: Harness):
    """A yielded child's closure may hold a reference: it lands as through
    ``/members`` (a flagged, expanded, edgeless instance, never scheduled),
    and the child runs against the referenced completion. A reference item
    that is not observed complete is refused there too."""
    x = item("X")
    ref = reference(x)
    child = item("Child", upstreams=[ref])
    parent = item("Parent")
    build, plan = await h.planned([parent], [parent])
    execution = await h.start(plan.id, parent)

    bad = ref.model_copy(update={"observed_complete": False})
    with pytest.raises(BadRequest) as exc:
        await h.yield_(plan.id, parent, execution, [bad, child], [child])
    assert exc.value.code == "reference_item_invalid"

    await h.yield_(plan.id, parent, execution, [ref, child], [child])
    instance = await h.instance(plan.deployment_id, ref)
    assert instance is not None and instance["is_reference"] is True
    assert (await h.task(x))["identity_provisional"] is True
    frontier = await h.frontier(build)
    assert task_ids(frontier.runnable) == {child.task_id}
    assert not frontier.blocked and not frontier.discovery_jobs


# --------------------------------------------------------------------------
# A reference beside the member: shadowed, never displacing nor displaced
# --------------------------------------------------------------------------


async def _yielding_plan(h: Harness, members: list[RegistrationItem]):
    """A sealed plan holding ``members`` plus a root ``Parent`` that is
    claimed; returns (build, plan, parent, execution)."""
    parent = item("Parent")
    roots = [parent] + [m for m in members if not m.is_reference]
    build, plan = await h.planned(roots, [*members, parent], seal=True)
    execution = await h.start(plan.id, parent)
    return build, plan, parent, execution


async def test_yielded_reference_beside_a_real_member(h: Harness):
    """The plan holds the real task; a yield brings a reference to it. The
    reference is accepted (inserted, its edges recorded) and the member is
    unchanged. The child depending on the reference is gated on the task:
    not runnable while it is PENDING, runnable once it completes, and
    skipped when it fails."""
    x = item("X")
    build, plan, parent, execution = await _yielding_plan(h, [x])
    ref = reference(x)
    child = item("Child", upstreams=[ref])
    await h.yield_(plan.id, parent, execution, [ref, child], [child])

    members = await h.members(plan.id)
    assert members[x.task_id]["instance_hash"] == x.instance_hash
    ref_row = await h.instance(plan.deployment_id, ref)
    assert ref_row is not None and ref_row["is_reference"] is True
    assert (child.instance_hash, ref.instance_hash) in await h.edges(plan.deployment_id)
    task = await h.task(x)
    assert (task["identity_provisional"], task["status"]) == (False, "pending")
    frontier = await h.frontier(build)
    assert task_ids(frontier.runnable) == {x.task_id}
    assert not frontier.blocked
    assert frontier.closure is None or not frontier.closure.conflicts

    # Failure propagates over the edge to the shadowed reference.
    execution_x = await h.start(plan.id, x)
    await h.transition(plan.id, x, Transition.fail(execution_x, "boom"))
    result = await h.skip_blocked(build)
    assert child.task_id in result.skipped


async def test_yielded_reference_gates_until_the_real_member_completes(h: Harness):
    x = item("X")
    build, plan, parent, execution = await _yielding_plan(h, [x])
    ref = reference(x)
    child = item("Child", upstreams=[ref])
    await h.yield_(plan.id, parent, execution, [ref, child], [child])
    assert child.task_id not in task_ids((await h.frontier(build)).runnable)
    await h.run(plan.id, x)
    assert task_ids((await h.frontier(build)).runnable) == {child.task_id}


async def test_yielded_real_task_beside_a_reference_member(h: Harness):
    """The plan holds a reference; a yield brings the real task (seen
    missing). The real instance is accepted and its identity and
    observation apply to the task, but the member stays the reference: it
    is never runnable nor a discovery job, it is blocked, a claim on it is
    409, and the child depending on the real instance is gated on the
    task."""
    x = item("X")
    ref = reference(x)
    down = item("Down", upstreams=[ref])
    build, plan, parent, execution = await _yielding_plan(h, [ref, down])
    real = observed(x, False)
    child = item("Child", upstreams=[x])
    await h.yield_(plan.id, parent, execution, [real, child], [child])

    members = await h.members(plan.id)
    assert members[x.task_id]["instance_hash"] == ref.instance_hash
    real_row = await h.instance(plan.deployment_id, x)
    assert real_row is not None and real_row["is_reference"] is False
    task = await h.task(x)
    assert (task["identity_provisional"], task["status"]) == (False, "pending")

    frontier = await h.frontier(build)
    assert x.task_id not in task_ids(frontier.runnable)
    assert x.task_id not in task_ids(frontier.discovery_jobs)
    assert task_ids(frontier.blocked) == {x.task_id}
    assert not {down.task_id, child.task_id} & task_ids(frontier.runnable)
    assert frontier.closure is None or not frontier.closure.conflicts
    with pytest.raises(Conflict) as exc:
        await h.start(plan.id, ref)
    assert exc.value.code == "reference_not_runnable"


async def test_two_real_instances_still_conflict(h: Harness):
    """Real against real is unchanged: 409 ``instance_conflict``."""
    x = item("X", extra={"a": 1})
    other = item("X", extra={"a": 2})
    assert other.task_id == x.task_id and other.instance_hash != x.instance_hash
    _, plan, parent, execution = await _yielding_plan(h, [x])
    child = item("Child", upstreams=[other])
    with pytest.raises(Conflict) as exc:
        await h.yield_(plan.id, parent, execution, [other, child], [child])
    assert exc.value.code == "instance_conflict"
