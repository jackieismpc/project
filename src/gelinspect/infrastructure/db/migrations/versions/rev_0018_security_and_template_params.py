"""用户增加密码修改时间；模板与试验增加孵育时间和目标温度字段。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 users、templates、experiments 添加新字段。"""
    op.add_column("users", sa.Column("password_changed_at", sa.String(64), nullable=True))
    op.add_column(
        "templates",
        sa.Column(
            "incubation_minutes",
            sa.Float(),
            nullable=False,
            server_default=sa.text("60.0"),
        ),
    )
    op.add_column(
        "templates",
        sa.Column(
            "temperature_target_c",
            sa.Float(),
            nullable=False,
            server_default=sa.text("37.0"),
        ),
    )
    op.add_column("experiments", sa.Column("incubation_minutes", sa.Float(), nullable=True))
    op.add_column("experiments", sa.Column("temperature_target_c", sa.Float(), nullable=True))


def downgrade() -> None:
    """移除新增字段。"""
    op.execute("ALTER TABLE experiments DROP COLUMN temperature_target_c")
    op.execute("ALTER TABLE experiments DROP COLUMN incubation_minutes")
    op.execute("ALTER TABLE templates DROP COLUMN temperature_target_c")
    op.execute("ALTER TABLE templates DROP COLUMN incubation_minutes")
    op.execute("ALTER TABLE users DROP COLUMN password_changed_at")
