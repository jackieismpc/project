"""users 与 reports 表增加电子签名字段。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为 users 和 reports 表添加电子签名路径与哈希字段。"""
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("signature_path", sa.String(256), nullable=True))
        batch_op.add_column(sa.Column("signature_sha256", sa.String(64), nullable=True))
        batch_op.add_column(
            sa.Column("signature_updated_at", sa.DateTime(timezone=True), nullable=True)
        )
    with op.batch_alter_table("reports") as batch_op:
        batch_op.add_column(sa.Column("signer_signature_path", sa.String(256), nullable=True))
        batch_op.add_column(sa.Column("signer_signature_sha256", sa.String(64), nullable=True))


def downgrade() -> None:
    """移除电子签名字段。"""
    with op.batch_alter_table("reports") as batch_op:
        batch_op.drop_column("signer_signature_sha256")
        batch_op.drop_column("signer_signature_path")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("signature_updated_at")
        batch_op.drop_column("signature_sha256")
        batch_op.drop_column("signature_path")
