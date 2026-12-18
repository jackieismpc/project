"""用户表增加独立的签署密码失败计数与签署锁定截止时间。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 users 表添加签署密码锁定字段。"""
    op.add_column(
        "users",
        sa.Column(
            "sign_failed_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("users", sa.Column("sign_locked_until", sa.String(64), nullable=True))


def downgrade() -> None:
    """移除新增的签署锁定字段。"""
    op.execute("ALTER TABLE users DROP COLUMN sign_locked_until")
    op.execute("ALTER TABLE users DROP COLUMN sign_failed_attempts")
