"""add completed task references: is_reference, identity_provisional, build opt-in

A completed task reference states an already built task by its id, from a
class other than the task's own (the task was built, but its class is
gone or no longer validates its stored body). It registers as an instance of the
referenced completion (STA-191):

- ``task_instance.is_reference``: the instance is a reference. It lands
  expanded with no edges, and the frontier and the claim never hand it out.
- ``task.identity_provisional``: the task row was created by a reference,
  so its identity columns are the reference class's, not the task's own. A
  later real registration overwrites them and clears the flag.
- ``build.allow_reference_completion``: opt-in, set at build creation. By
  default a reference's observation completes the task only while its
  identity is provisional; with the flag, like any observation.

All three ``boolean NOT NULL DEFAULT false``: a constant default, so adding
them is a catalog-only change (Postgres 11+), and every existing row reads
as an ordinary instance, a task with its own identity, and a build without
the opt-in. One short transaction under a ``lock_timeout``, so a long
transaction holding any of the tables makes the migration fail fast rather
than queue every query behind it.

**Rolling deploys and rollback.** The schema change is additive: an old
server neither reads nor writes these columns, and only a new one accepts a
reference item or the build flag (an old one refuses the unknown fields at
validation, 422). But an old server does not *understand* the rows a new
one writes: it would hand out an invalidated reference member as runnable,
and compare a real registration against a provisional row's identity (409
``task_identity_conflict``). So:

- finish the rollout (no old instance serving) before any build registers a
  reference; a build that uses none writes nothing old servers misread;
- rolling the image back is unsafe while reference instances or provisional
  task rows exist, and so is a downgrade: dropping the columns leaves a
  reference as an ordinary, expanded, edgeless instance, which a frontier
  hands out after an invalidation.

Revision ID: d638c2c3509a
Revises: 5f1b7c3e9a20
Create Date: 2026-12-22 13:13:11.728573

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d638c2c3509a"
down_revision: Union[str, Sequence[str], None] = "5f1b7c3e9a20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: How long each ``ALTER TABLE`` waits for its table's lock before failing.
LOCK_TIMEOUT = "5s"


def _flag(name: str) -> sa.Column:
    return sa.Column(
        name, sa.Boolean(), server_default=sa.text("false"), nullable=False
    )


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column("build", _flag("allow_reference_completion"))
    op.add_column("task", _flag("identity_provisional"))
    op.add_column("task_instance", _flag("is_reference"))


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("task_instance", "is_reference")
    op.drop_column("task", "identity_provisional")
    op.drop_column("build", "allow_reference_completion")
