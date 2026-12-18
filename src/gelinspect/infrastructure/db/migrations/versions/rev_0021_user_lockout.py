"""用户表增加持久化登录失败计数、锁定次数、临时锁定截止时间与永久锁定标记。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 users 表添加持久化锁定字段。"""
    op.add_column(
        "users",
        sa.Column(
            "failed_login_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "lockout_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("users", sa.Column("locked_until", sa.String(64), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "permanently_locked",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    """移除新增的锁定字段。"""
    op.execute("ALTER TABLE users DROP COLUMN permanently_locked")
    op.execute("ALTER TABLE users DROP COLUMN locked_until")
    op.execute("ALTER TABLE users DROP COLUMN lockout_count")
    op.execute("ALTER TABLE users DROP COLUMN failed_login_attempts")
