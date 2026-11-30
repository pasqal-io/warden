"""rename sessions.slurm_job_id to scheduler_job_id

Revision ID: 2d7f5a8a7f26
Revises: 6c4fad0bfc30
Create Date: 2026-11-30 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2d7f5a8a7f26"
down_revision: Union[str, Sequence[str], None] = "6c4fad0bfc30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rename(old: str, new: str) -> None:
    with op.batch_alter_table("sessions") as batch_op:
        batch_op.alter_column(
            old,
            new_column_name=new,
            existing_type=sa.String(length=255),
            existing_nullable=False,
        )


def upgrade() -> None:
    """Upgrade schema."""
    _rename("slurm_job_id", "scheduler_job_id")


def downgrade() -> None:
    """Downgrade schema."""
    _rename("scheduler_job_id", "slurm_job_id")
