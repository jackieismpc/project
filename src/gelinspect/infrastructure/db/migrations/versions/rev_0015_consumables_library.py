"""新增 consumables 耗材库表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建 consumables 表。"""
    op.create_table(
        "consumables",
        sa.Column("consumable_id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("product_code", sa.String(128), nullable=False),
        sa.Column("batch_no", sa.String(128), nullable=False),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("labeled_sensitivity", sa.Float(), nullable=True),
        sa.Column("raw_code", sa.Text(), nullable=False, server_default=""),
        sa.Column("manufacturer", sa.String(128), nullable=False, server_default=""),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(64), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("kind", "batch_no", name="uq_consumables_kind_batch"),
    )
    op.create_index("ix_consumables_kind_updated", "consumables", ["kind", "updated_at"])


def downgrade() -> None:
    """移除 consumables 表。"""
    op.drop_index("ix_consumables_kind_updated", table_name="consumables")
    op.drop_table("consumables")
