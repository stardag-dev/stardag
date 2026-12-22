"""Shadowed instances: a reference beside the member it stands for.

A plan holds one member per completion. A completed task reference (STA-191)
is the one exception to "another instance of a held completion is 409
``instance_conflict``": when the plan already holds a member for a task and
either the held instance or another instance of that task is a reference,
the other instance is accepted (inserted, its edges recorded) but never
admitted. In a plan, the first settled construction of an id wins, and a
reference never displaces nor is displaced. Such a non-member instance is
**shadowed** by the member.

Gating is unchanged by it, because the runnable rule reads an upstream's
*task* status: an edge from a member to a shadowed instance gates exactly
as an edge to the member would. The walks that follow edges within a plan
(closure, the seal's closure check, skip-blocked and the exclusion
cascade, the plan graph) therefore treat a shadowed instance as its
member: closure neither admits it nor walks past it, the seal check does
not count an edge to it as open, and the downstream walks step from a
member to every instance of its task in the plan's scope.

The fragments below are SQL, parameterised by ``:plan``.
"""

from __future__ import annotations

#: ``ui`` (a ``task_instance`` row) is shadowed in plan ``:plan``.
SHADOWED = """EXISTS (
        SELECT 1 FROM plan_member hm
        JOIN task_instance hi ON hi.id = hm.instance_id
        WHERE hm.plan_id = :plan AND hm.task_pk = {ui}.task_pk
          AND hm.instance_id <> {ui}.id
          AND (hi.is_reference OR {ui}.is_reference)
    )"""


def shadowed(alias: str) -> str:
    """:data:`SHADOWED` for the ``task_instance`` alias ``alias``."""
    return SHADOWED.format(ui=alias)


def edges_from_task(walked: str, edge: str = "e") -> str:
    """Join ``task_instance_dependency`` as ``edge`` on every edge whose
    upstream is an instance of the task of member instance ``walked``
    (``<cte alias>.instance_id``), in the member's scope: the member's own
    instance, and any instance it shadows. A downstream walk steps over
    these, so an edge to a shadowed instance propagates like one to the
    member."""
    return (
        f" JOIN task_instance wi ON wi.id = {walked}"
        " JOIN task_instance si ON si.deployment_id = wi.deployment_id"
        "   AND si.settings_hash = wi.settings_hash AND si.task_pk = wi.task_pk"
        f" JOIN task_instance_dependency {edge}"
        f"   ON {edge}.upstream_instance_id = si.id"
    )
