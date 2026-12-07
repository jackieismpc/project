"""reports 表增加取消签署审计字段。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 reports 表添加 revoked_at、revoked_by、revocation_reason。"""
    with op.batch_alter_table("reports") as batch_op:
        batch_op.add_column(sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("revoked_by", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("revocation_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    """移除取消签署字段。"""
    with op.batch_alter_table("reports") as batch_op:
        batch_op.drop_column("revocation_reason")
        batch_op.drop_column("revoked_by")
        batch_op.drop_column("revoked_at")
