"""add completed task references: task_instance.is_reference, task.identity_provisional

A completed task reference states an already built task by its id, from a
class other than the task's own (the original class may be gone, or the
asset was never built by Stardag). It registers as an instance of the
referenced completion (STA-191):

- ``task_instance.is_reference``: the instance is a reference. It lands
  expanded with no edges, and the frontier and the claim never hand it out.
- ``task.identity_provisional``: the task row was created by a reference,
  so its identity columns are the reference class's, not the task's own. A
  later real registration overwrites them and clears the flag.

Both ``boolean NOT NULL DEFAULT false``: a constant default, so adding them
is a catalog-only change (Postgres 11+), and every existing row reads as an
ordinary instance and a task with its own identity. One short transaction
under a ``lock_timeout``, so a long transaction holding either table makes
the migration fail fast rather than queue every query behind it.

Additive in both directions of a rolling deploy: an old server never reads
or writes either column, and only a new one accepts a reference item (an
old one refuses the unknown field at validation). Downgrade drops both
columns; a reference instance then reads as an ordinary, expanded, edgeless
instance of its task, which a frontier could hand out after an
invalidation, so downgrade only with no reference instances in use.

Revision ID: 59e82cc148a0
Revises: 5f1b7c3e9a20
Create Date: 2026-12-22 12:27:45.646689

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "59e82cc148a0"
down_revision: Union[str, Sequence[str], None] = "5f1b7c3e9a20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: How long each ``ALTER TABLE`` waits for its table's lock before failing.
LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column(
        "task",
        sa.Column(
            "identity_provisional",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "task_instance",
        sa.Column(
            "is_reference",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("task_instance", "is_reference")
    op.drop_column("task", "identity_provisional")
