"""审计链重建锚点：分段表增加锚点标记，并新增重建记录表。

Revision ID: 0023
Revises: 0022
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 audit_chain_segments 增加 is_anchor 字段并创建 audit_chain_rebuilds 表。"""
    op.add_column(
        "audit_chain_segments",
        sa.Column(
            "is_anchor",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_table(
        "audit_chain_rebuilds",
        sa.Column("rebuild_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("rebuilt_at", sa.String(length=64), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("previous_failure", sa.String(length=48), nullable=True),
        sa.Column("previous_first_bad_seq", sa.Integer(), nullable=True),
        sa.Column("sealed_through_seq", sa.Integer(), nullable=False),
        sa.Column("new_from_seq", sa.Integer(), nullable=False),
        sa.Column("new_key_id", sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint("rebuild_id", name=op.f("pk_audit_chain_rebuilds")),
    )


def downgrade() -> None:
    """移除 audit_chain_rebuilds 表与 is_anchor 字段。"""
    op.drop_table("audit_chain_rebuilds")
    op.execute("ALTER TABLE audit_chain_segments DROP COLUMN is_anchor")
