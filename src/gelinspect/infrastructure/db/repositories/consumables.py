"""耗材库仓储：支持增删改查及按种类和批号检索。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from gelinspect.domain.enums import ReagentKind
from gelinspect.infrastructure.db.models import ConsumableRow
from gelinspect.infrastructure.db.repositories._common import SessionProvider, translate_lock_errors
from gelinspect.interfaces.storage import ConsumableRecord, ConsumableRepository, DuplicateError


def _to_record(row: ConsumableRow) -> ConsumableRecord:
    """ORM 行转耗材记录。"""
    return ConsumableRecord(
        consumable_id=row.consumable_id,
        kind=ReagentKind(row.kind),
        product_code=row.product_code,
        batch_no=row.batch_no,
        expiry_date=row.expiry_date,
        labeled_sensitivity=row.labeled_sensitivity,
        raw_code=row.raw_code,
        manufacturer=row.manufacturer,
        note=row.note,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlConsumableRepository(ConsumableRepository):
    """基于 SQLAlchemy 的耗材库仓储。"""

    def __init__(self, sessions: SessionProvider) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
        """
        self._sessions = sessions

    def list_all(self, kind: ReagentKind | None = None, limit: int = 500) -> list[ConsumableRecord]:
        """列出耗材库记录，按最近更新时间倒序。"""
        with self._sessions() as session:
            stmt = select(ConsumableRow).order_by(ConsumableRow.updated_at.desc()).limit(limit)
            if kind is not None:
                stmt = stmt.where(ConsumableRow.kind == kind.value)
            rows = session.scalars(stmt).all()
            return [_to_record(row) for row in rows]

    def get(self, consumable_id: str) -> ConsumableRecord | None:
        """按标识读取单条耗材，不存在时返回 None。"""
        with self._sessions() as session:
            row = session.get(ConsumableRow, consumable_id)
            return None if row is None else _to_record(row)

    def find_by_kind_and_batch(self, kind: ReagentKind, batch_no: str) -> ConsumableRecord | None:
        """按种类和批号精确查找耗材，不存在时返回 None。"""
        with self._sessions() as session:
            row = session.scalar(
                select(ConsumableRow).where(
                    ConsumableRow.kind == kind.value,
                    ConsumableRow.batch_no == batch_no,
                )
            )
            return None if row is None else _to_record(row)

    def save(self, record: ConsumableRecord) -> None:
        """新增或更新一条耗材记录。

        Raises:
            DuplicateError: 同一种类和批号已存在。
            StorageBusyError: 等写锁超时，什么都没有写入。
        """
        try:
            with translate_lock_errors(), self._sessions() as session:
                row = session.get(ConsumableRow, record.consumable_id)
                if row is None:
                    row = ConsumableRow(
                        consumable_id=record.consumable_id,
                        kind=record.kind.value,
                        product_code=record.product_code,
                        batch_no=record.batch_no,
                        expiry_date=record.expiry_date,
                        labeled_sensitivity=record.labeled_sensitivity,
                        raw_code=record.raw_code,
                        manufacturer=record.manufacturer,
                        note=record.note,
                        created_by=record.created_by,
                        created_at=record.created_at,
                        updated_at=record.updated_at,
                    )
                    session.add(row)
                else:
                    row.kind = record.kind.value
                    row.product_code = record.product_code
                    row.batch_no = record.batch_no
                    row.expiry_date = record.expiry_date
                    row.labeled_sensitivity = record.labeled_sensitivity
                    row.raw_code = record.raw_code
                    row.manufacturer = record.manufacturer
                    row.note = record.note
                    row.updated_at = record.updated_at
                session.flush()
        except IntegrityError as exc:
            raise DuplicateError(
                f"耗材库中已存在相同的种类与批号：{record.kind.value} / {record.batch_no}"
            ) from exc

    def delete(self, consumable_id: str) -> bool:
        """删除一条耗材记录，存在并删除返回 True。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(ConsumableRow, consumable_id)
            if row is None:
                return False
            session.delete(row)
            return True
