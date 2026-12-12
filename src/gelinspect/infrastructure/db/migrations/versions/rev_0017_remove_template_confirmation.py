"""移除模板的 ``needs_confirmation`` 兼容字段。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """删除 templates 表中仅服务于旧数据的 ``needs_confirmation`` 列。

    用 ``ALTER TABLE ... DROP COLUMN`` 而非批量重建，避免在启用外键约束时重建
    ``templates`` 表把 ``template_items`` 里的子行一并清掉。
    """
    op.execute("ALTER TABLE templates DROP COLUMN needs_confirmation")


def downgrade() -> None:
    """恢复 ``needs_confirmation`` 列，默认 False。"""
    op.add_column(
        "templates",
        sa.Column("needs_confirmation", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
