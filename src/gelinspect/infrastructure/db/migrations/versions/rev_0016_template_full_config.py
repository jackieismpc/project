"""模板增加试剂预设、MVD、内毒素限值及试管样品批号字段。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 templates 和 template_items 表添加完整配置字段。"""
    with op.batch_alter_table("templates") as batch_op:
        batch_op.add_column(
            sa.Column("reagent_presets_json", sa.Text(), nullable=False, server_default="[]")
        )
        batch_op.add_column(sa.Column("mvd", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("endotoxin_limit", sa.Float(), nullable=True))
    with op.batch_alter_table("template_items") as batch_op:
        batch_op.add_column(
            sa.Column("sample_batch_no", sa.String(128), nullable=False, server_default="")
        )


def downgrade() -> None:
    """移除模板完整配置字段。"""
    with op.batch_alter_table("template_items") as batch_op:
        batch_op.drop_column("sample_batch_no")
    with op.batch_alter_table("templates") as batch_op:
        batch_op.drop_column("endotoxin_limit")
        batch_op.drop_column("mvd")
        batch_op.drop_column("reagent_presets_json")
