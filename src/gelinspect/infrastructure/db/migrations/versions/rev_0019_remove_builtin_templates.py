"""清理旧数据库中的内置模板，模板全部由用户自行新建。"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """删除 templates 表中 builtin = 1 的内置模板（级联清理其 template_items）。"""
    op.execute(
        "DELETE FROM template_items "
        "WHERE template_id IN (SELECT template_id FROM templates WHERE builtin = 1)"
    )
    op.execute("DELETE FROM templates WHERE builtin = 1")


def downgrade() -> None:
    """内置模板不再自动恢复。"""
    return None
