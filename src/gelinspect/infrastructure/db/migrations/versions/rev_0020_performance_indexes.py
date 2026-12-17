"""补充性能索引：报告按范围和时间查询、耗材按更新时间排序、试剂批号按类型去重。"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建缺失的高频查询索引。"""
    op.create_index("ix_reports_scope_created_at", "reports", ["scope", "created_at"])
    op.create_index("ix_consumables_updated_at", "consumables", ["updated_at"])
    op.create_index("ix_reagent_batches_kind_batch_no", "reagent_batches", ["kind", "batch_no"])


def downgrade() -> None:
    """移除本迁移新增的索引。"""
    op.drop_index("ix_reagent_batches_kind_batch_no", table_name="reagent_batches")
    op.drop_index("ix_consumables_updated_at", table_name="consumables")
    op.drop_index("ix_reports_scope_created_at", table_name="reports")
