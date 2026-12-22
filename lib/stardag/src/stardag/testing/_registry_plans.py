"""Plans, registration and the frontier of
:class:`~stardag.testing.InMemoryRegistry` — the server's registration and
transition services, in memory (design.md, "Registration", "The runnable
rule"). The member transitions are in :mod:`._registry_transitions`."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

from stardag.build._registration import new_id
from stardag.registry import (
    BuildFrontier,
    FrontierBlocked,
    FrontierMember,
    MembersResult,
    PlanInfo,
    RegistrationItem,
)
from stardag.testing._registry_state import (
    ACTIONABLE,
    CLOCK_SKEW_TOLERANCE,
    Event,
    InstanceRow,
    MemberRow,
    PlanRow,
    TaskRow,
    refuse,
)
from stardag.testing._registry_transitions import TransitionsMixin


def plan_info(plan: PlanRow, *, created: bool = False) -> PlanInfo:
    return PlanInfo(
        id=plan.id,
        build_id=plan.build_id,
        deployment_id=plan.deployment_id,
        settings_hash=plan.settings_hash,
        generation=plan.generation,
        activated_at=plan.activated_at,
        sealed_at=plan.sealed_at,
        superseded_at=plan.superseded_at,
        created=created,
    )


class PlansMixin(TransitionsMixin):
    """See the module docstring."""

    # -- registration -----------------------------------------------------------------

    def _register_items(
        self,
        plan: PlanRow,
        items: Sequence[RegistrationItem],
        *,
        as_roots: bool,
        dynamic: Collection[str] = (),
        sealed_members: bool = False,
    ) -> MembersResult:
        """Register one chunk. ``sealed_members`` marks ``/members`` on a
        sealed plan, where an instance expanded before this chunk may not
        gain edges (``/yield`` may)."""
        now = self.now()
        counts = dict.fromkeys(MembersResult.model_fields, 0)
        by_hash: dict[str, RegistrationItem] = {}
        for item in items:
            if item.observed_at > now + CLOCK_SKEW_TOLERANCE:
                raise refuse(
                    "clock_skew", "observed_at is ahead of the registry", status=400
                )
            if item.is_reference and (
                item.declared_upstreams != [] or not item.observed_complete
            ):
                raise refuse(
                    "reference_item_invalid",
                    "a reference item is a complete leaf",
                    status=400,
                )
            seen = by_hash.get(item.instance_hash)
            if seen is not None and (
                seen.body != item.body or seen.task_id != item.task_id
            ):
                raise refuse("instance_body_conflict", "two bodies under one hash")
            by_hash[item.instance_hash] = item
        ordered = sorted(by_hash.values(), key=lambda i: (i.task_id, i.instance_hash))
        members = self.members.setdefault(plan.id, {})
        scope = (plan.deployment_id, plan.settings_hash)
        instance_of: dict[str, UUID] = {}
        for item in ordered:
            task = self.tasks.get(item.task_id)
            identity = (
                item.task_namespace,
                item.task_name,
                item.version,
                item.output_uri,
            )
            if task is not None and task.seeded and task.output_uri is None:
                # A row ``add_instance`` seeded: the registration knows the
                # output URI it could not. (Test-double only.)
                task.output_uri = item.output_uri
                task.seeded = False
            if task is None:
                task = TaskRow(
                    item.task_id,
                    *identity,
                    status_at=now,
                    identity_provisional=item.is_reference,
                )
                self.tasks[item.task_id] = task
                counts["tasks_created"] += 1
            elif item.is_reference:
                # A reference never conflicts on identity: it is an
                # instance of the task it names, whatever its own class.
                pass
            elif task.identity_provisional:
                # The first real item of a task a reference created.
                (
                    task.task_namespace,
                    task.task_name,
                    task.version,
                    task.output_uri,
                ) = identity
                task.identity_provisional = False
            elif (
                task.task_namespace,
                task.task_name,
                task.version,
                task.output_uri,
            ) != identity:
                raise refuse("task_identity_conflict", f"task {item.task_id}")
            key = (*scope, item.instance_hash)
            instance_id = self.instance_index.get(key)
            if instance_id is None:
                instance_id = new_id()
                self.instances[instance_id] = InstanceRow(
                    instance_id,
                    *scope,
                    item.instance_hash,
                    item.task_id,
                    dict(item.body),
                    is_reference=item.is_reference,
                )
                self.instance_index[key] = instance_id
                counts["instances_created"] += 1
            elif self.instances[instance_id].body != item.body:
                raise refuse("instance_body_conflict", f"instance {item.instance_hash}")
            instance_of[item.instance_hash] = instance_id
        if sealed_members and plan.sealed_at is not None:
            self._refuse_edge_growth(plan, ordered, instance_of)
        for item in ordered:
            instance = self.instances[instance_of[item.instance_hash]]
            if item.declared_upstreams is not None:
                for upstream_hash in item.declared_upstreams:
                    upstream_id = self.instance_index.get((*scope, upstream_hash))
                    if upstream_id is None:
                        raise refuse(
                            "unknown_upstream",
                            f"upstream {upstream_hash} is not an instance in this scope",
                            status=400,
                        )
                    if upstream_id not in instance.upstreams:
                        instance.upstreams[upstream_id] = False
                        counts["edges_created"] += 1
                    if self._admit(plan, self.instances[upstream_id], "closure"):
                        counts["closure_admitted"] += 1
                instance.expanded = True
            admitted_by = (
                "root"
                if as_roots
                else ("dynamic" if item.instance_hash in dynamic else "static")
            )
            if self._admit(plan, instance, admitted_by, is_root=as_roots):
                counts["members_admitted"] += 1
                self.log(Event("TASK_PENDING", item.task_id, plan.build_id, plan.id))
            elif as_roots:
                members[item.task_id].is_root = True
            self._observe(plan, self.tasks[item.task_id], item, counts)
        return MembersResult(**counts)

    def _refuse_edge_growth(
        self,
        plan: PlanRow,
        items: Sequence[RegistrationItem],
        instance_of: Mapping[str, UUID],
    ) -> None:
        """``plan_sealed`` for an instance expanded before this chunk that
        declares an upstream it has no edge to (the registry's sealed-plan
        rule for ``/members``). Checked before anything of the chunk lands.
        As the registry does, every declared upstream of the whole chunk is
        resolved first, and any unknown one is refused as such, whatever
        the order of the items or of their upstreams."""
        scope = (plan.deployment_id, plan.settings_hash)
        wanted = {h for item in items for h in item.declared_upstreams or ()}
        missing = sorted(h for h in wanted if (*scope, h) not in self.instance_index)
        if missing:
            raise refuse(
                "unknown_upstream",
                "declared upstreams must exist as instances in the plan's scope",
                status=400,
                instance_hashes=missing,
            )
        grown = sorted(
            item.task_id
            for item in items
            if item.declared_upstreams is not None
            and self.instances[instance_of[item.instance_hash]].expanded
            and any(
                self.instance_index[(*scope, h)]
                not in self.instances[instance_of[item.instance_hash]].upstreams
                for h in item.declared_upstreams
            )
        )
        if grown:
            raise refuse(
                "plan_sealed",
                "the plan is sealed: an already-expanded instance cannot gain"
                " edges through it",
                task_ids=grown,
            )

    def _admit(
        self,
        plan: PlanRow,
        instance: InstanceRow,
        admitted_by: str,
        *,
        is_root: bool = False,
    ) -> bool:
        members = self.members.setdefault(plan.id, {})
        member = members.get(instance.task_id)
        if member is None:
            members[instance.task_id] = MemberRow(
                instance.task_id, instance.id, is_root, admitted_by
            )
            return True
        if member.instance_id != instance.id:
            other = self.instances[member.instance_id]
            if other.is_reference or instance.is_reference:
                # A reference and the real task (or two references) are two
                # claims about one output: the member the plan holds stands,
                # and an edge to the other instance gates on the task.
                return False
            fields = sorted(
                k
                for k in other.body.keys() | instance.body.keys()
                if other.body.get(k) != instance.body.get(k)
            )
            raise refuse(
                "instance_conflict",
                f"the plan already holds another instance of task {instance.task_id}",
                task_id=instance.task_id,
                fields=fields,
            )
        return False

    def _observe(
        self,
        plan: PlanRow,
        task: TaskRow,
        item: RegistrationItem,
        counts: dict[str, int],
    ) -> None:
        if (
            item.is_reference
            and not task.identity_provisional
            and not self.builds[plan.build_id].allow_reference_completion
        ):
            # A reference's own check completes only a task no real class
            # registered, unless the build allows it: otherwise the member
            # is reported blocked while the task is not COMPLETED.
            return
        if item.observed_complete:
            if task.status != "completed" and not self.live(task):
                if task.status == "running":
                    self.close_claim(task, "lapsed")
                self.move(task, "completed")
                task.completed_at = self.now()
                counts["completed"] += 1
                self.log(
                    Event(
                        "TASK_OBSERVED_COMPLETE", task.task_id, plan.build_id, plan.id
                    )
                )
        elif task.status == "completed" and (
            task.completed_at is None or task.completed_at < item.observed_at
        ):
            self.move(task, "pending")
            task.completed_at = None
            counts["invalidated"] += 1
            self.log(Event("TASK_INVALIDATED", task.task_id, plan.build_id, plan.id))

    def _check_settings(self, settings: Mapping[str, str]) -> None:
        for key, value in settings.items():
            if not isinstance(value, str):
                raise refuse("invalid_settings", key, status=400)
            if key.startswith(("STARDAG_", "MODAL_")):
                raise refuse("reserved_settings_key", key, status=400)

    def plan_create(
        self,
        build_id: UUID,
        *,
        plan_id: UUID,
        deployment_id: UUID,
        settings: Mapping[str, str],
        roots: Sequence[RegistrationItem],
    ) -> PlanInfo:
        from stardag.testing._registry_state import settings_hash

        self._record(
            "plan_create",
            build_id=build_id,
            plan_id=plan_id,
            deployment_id=deployment_id,
            settings=dict(settings),
            roots=list(roots),
        )
        with self.transaction():
            if not roots:
                raise refuse("no_roots", status=400)
            if any(r.declared_upstreams is not None for r in roots):
                raise refuse("root_declared_upstreams", status=400)
            build = self.build(build_id)
            if {r.task_id for r in roots} != set(build.root_task_ids):
                raise refuse("root_mismatch", status=400)
            deployment = self.deployments.get(deployment_id)
            if deployment is None:
                raise refuse("unknown_deployment", status=400)
            if deployment.activated_at is None:
                raise refuse("deployment_not_activated", status=400)
            self._check_settings(settings)
            shash = settings_hash(settings)
            self.settings.setdefault(shash, dict(settings))
            existing = next(
                (
                    p
                    for p in self.plans.values()
                    if p.build_id == build_id
                    and p.deployment_id == deployment_id
                    and p.settings_hash == shash
                ),
                None,
            )
            if existing is not None:
                recorded = {
                    self.instances[m.instance_id].instance_hash
                    for m in self.members.get(existing.id, {}).values()
                    if m.is_root
                }
                if recorded != {r.instance_hash for r in roots}:
                    raise refuse("root_instance_conflict", "start a new build")
                self._register_items(existing, roots, as_roots=True)
                return plan_info(existing)
            if plan_id in self.plans:
                raise refuse("plan_id_conflict")
            generation = 1 + max(
                (p.generation for p in self.plans.values() if p.build_id == build_id),
                default=0,
            )
            plan = PlanRow(plan_id, build_id, deployment_id, shash, generation)
            plan.created_at = self.now()
            if generation == 1:
                plan.activated_at = self.now()
            self.plans[plan_id] = plan
            self._register_items(plan, roots, as_roots=True)
            return plan_info(plan, created=True)

    def plan_register_members(
        self, plan_id: UUID, items: Sequence[RegistrationItem]
    ) -> MembersResult:
        self._record("plan_register_members", plan_id=plan_id, items=list(items))
        if len(items) > 1000:
            raise refuse("chunk_too_large", status=400)
        with self.transaction():
            plan = self.plan(plan_id)
            self._check_sealed(plan, items)
            return self._register_items(
                plan, items, as_roots=False, sealed_members=True
            )

    def _check_sealed(self, plan: PlanRow, items: Sequence[RegistrationItem]) -> None:
        """A sealed plan takes no new static structure through ``/members``:
        only a re-delivery of a member, or a discovery job's result (the
        first expansion of a member admitted unexpanded, with what it
        reaches in this chunk). A new edge on an instance expanded before
        the chunk is refused too (:meth:`_refuse_edge_growth`). New structure
        after the seal comes through ``/yield``."""
        if plan.sealed_at is None:
            return
        members = self.members.get(plan.id, {})
        scope = (plan.deployment_id, plan.settings_hash)

        def held(item: RegistrationItem) -> bool:
            member = members.get(item.task_id)
            return member is not None and member.instance_id == self.instance_index.get(
                (*scope, item.instance_hash)
            )

        by_hash = {i.instance_hash: i for i in items}
        stack = [
            i.instance_hash
            for i in items
            if held(i)
            and i.declared_upstreams is not None
            and not self.instances[members[i.task_id].instance_id].expanded
        ]
        reached: set[str] = set()
        while stack:
            h = stack.pop()
            if h in reached:
                continue
            reached.add(h)
            stack.extend(u for u in by_hash[h].declared_upstreams or () if u in by_hash)
        refused = sorted(
            i.task_id
            for i in items
            if i.task_id not in members and i.instance_hash not in reached
        )
        if refused:
            raise refuse("plan_sealed", "the plan is sealed", task_ids=refused)

    def _closure(self, plan: PlanRow) -> None:
        """Admit every upstream instance reachable over edges from a member
        (whatever its status), so membership and edges agree."""
        changed = True
        while changed:
            changed = False
            for member in list(self.members.get(plan.id, {}).values()):
                for upstream_id in self.instances[member.instance_id].upstreams:
                    if self._admit(plan, self.instances[upstream_id], "closure"):
                        changed = True

    def plan_seal(self, plan_id: UUID) -> PlanInfo:
        self._record("plan_seal", plan_id=plan_id)
        with self.transaction():
            plan = self.plan(plan_id)
            if plan.sealed_at is not None:
                return plan_info(plan)
            self._closure(plan)
            for member in self.members.get(plan.id, {}).values():
                if member.is_root:
                    instance = self.instances[member.instance_id]
                    if (
                        not instance.expanded
                        and self.tasks[member.task_id].status != "completed"
                    ):
                        raise refuse(
                            "plan_incomplete_registration", reason="roots_unexpanded"
                        )
            deployment = self.deployments[plan.deployment_id]
            self.verify_deployment_current(deployment)
            if any(
                p.build_id == plan.build_id and p.generation > plan.generation
                for p in self.plans.values()
            ):
                raise refuse("plan_superseded")
            now = self.now()
            plan.sealed_at = now
            if plan.activated_at is None:
                for other in self.plans.values():
                    if other.build_id == plan.build_id and other.active:
                        other.superseded_at = now
                plan.activated_at = now
            return plan_info(plan)

    def plan_roots(self, plan_id: UUID) -> list[FrontierMember]:
        plan = self.plan(plan_id)
        return [
            self._frontier_member(m)
            for m in self.members.get(plan.id, {}).values()
            if m.is_root
        ]

    # -- the frontier -------------------------------------------------------------------

    def _frontier_member(
        self,
        member: MemberRow,
        *,
        counts_for: UUID | None = None,
        running: bool = False,
    ) -> FrontierMember:
        """A member as the frontier lists it; ``counts_for`` (a build id)
        adds the ledger counts, as the server does on runnable and running
        items only, and ``running`` the end of an outstanding preemption
        restart's grace, as it does on running items."""
        instance = self.instances[member.instance_id]
        task = self.tasks[member.task_id]
        restart_expected_by = (
            task.claim_expires_at if running and task.preempted_at is not None else None
        )
        attempts, interruptions = (
            self.attempt_counts(counts_for, member.task_id)
            if counts_for is not None
            else (0, 0)
        )
        return FrontierMember(
            task_id=member.task_id,
            instance_id=instance.id,
            instance_hash=instance.instance_hash,
            status=self.tasks[member.task_id].status,
            is_root=member.is_root,
            body=dict(instance.body),
            attempts=attempts,
            interruptions=interruptions,
            restart_expected_by=restart_expected_by,
        )

    def attempt_counts(self, build_id: UUID, task_id: str) -> tuple[int, int]:
        """``(attempts, interruptions)`` of a task over the executions of
        **any** of the build's plans (D9; the server's
        ``services/frontier.attempt_counts``): an interruption is an
        execution whose claim was released ``interrupted`` or which ended
        ``interrupted`` or ``preempted``, counted once."""
        plan_ids = {p.id for p in self.plans.values() if p.build_id == build_id}
        rows = [
            e
            for e in self.executions.values()
            if e.task_id == task_id and e.plan_id in plan_ids
        ]
        interrupted = sum(
            1
            for e in rows
            if e.claim_outcome == "interrupted"
            or e.outcome in ("interrupted", "preempted")
        )
        return len(rows), interrupted

    def build_get_frontier(self, build_id: UUID) -> BuildFrontier:
        self._record("build_get_frontier", build_id=build_id)
        build = self.build(build_id)
        plan = self.active_plan(build_id)
        base: dict[str, Any] = dict(
            build_id=build_id,
            build_status=build.status,
            reactive_app_name=build.reactive_app_name,
            reactive_tick_kwargs=build.reactive_tick_kwargs,
        )
        if plan is None:
            return BuildFrontier(**base)
        self._closure(plan)
        runnable, discovery, running = [], [], []
        blocked: list[FrontierBlocked] = []
        complete = plan.sealed_at is not None
        for member in sorted(
            self.members.get(plan.id, {}).values(), key=lambda m: m.task_id
        ):
            if member.excluded_reason is not None:
                continue
            task = self.tasks[member.task_id]
            instance = self.instances[member.instance_id]
            if task.status != "completed":
                complete = False
            live = self.live(task)
            if instance.is_reference and task.status != "completed" and not live:
                # Never scheduled: reported, not handed out. A live claim
                # (another plan's execution of the real task) reads as
                # running, as on the server.
                blocked.append(
                    FrontierBlocked(
                        **self._frontier_member(member).model_dump(),
                        reason="reference_incomplete",
                    )
                )
                continue
            actionable = task.status in ACTIONABLE or (
                task.status == "running" and not live
            )
            if live:
                running.append(
                    self._frontier_member(member, counts_for=build_id, running=True)
                )
            elif not instance.expanded:
                if task.status != "completed":
                    discovery.append(self._frontier_member(member))
            elif actionable and not self._blocked(instance):
                runnable.append(self._frontier_member(member, counts_for=build_id))
        if build.status != "running":
            # A build that is not RUNNING hands out no work (the server's
            # frontier, services/frontier.py).
            runnable, discovery = [], []
        return BuildFrontier(
            **base,
            plan_id=plan.id,
            deployment_id=plan.deployment_id,
            settings_hash=plan.settings_hash,
            sealed=plan.sealed_at is not None,
            plan_complete=complete,
            runnable=runnable,
            discovery_jobs=discovery,
            running=running,
            blocked=blocked,
        )
