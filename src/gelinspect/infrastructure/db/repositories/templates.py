"""试验模板仓储。"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import delete, select

from gelinspect.domain.enums import ExperimentType, ReagentKind, TubeRole
from gelinspect.domain.templates import (
    ExperimentTemplate,
    TemplateReagentPreset,
    TemplateTubeItem,
)
from gelinspect.infrastructure.db.models import TemplateItemRow, TemplateRow
from gelinspect.infrastructure.db.repositories._common import (
    SessionProvider,
    translate_lock_errors,
)
from gelinspect.interfaces.storage import TemplateRepository


def serialize_reagent_presets(presets: tuple[TemplateReagentPreset, ...]) -> list[dict[str, Any]]:
    """把模板试剂预设转为可序列化的字典列表。"""
    return [
        {
            "kind": p.kind.value,
            "mode": p.mode,
            "raw_code": p.raw_code,
            "product_code": p.product_code,
            "batch_no": p.batch_no,
            "expiry_date": p.expiry_date.isoformat() if p.expiry_date else None,
            "labeled_sensitivity": p.labeled_sensitivity,
        }
        for p in presets
    ]


def deserialize_reagent_presets(
    raw: list[dict[str, Any]] | None,
) -> tuple[TemplateReagentPreset, ...]:
    """从字典列表还原模板试剂预设。"""
    if not raw:
        return ()
    result: list[TemplateReagentPreset] = []
    for item in raw:
        expiry_raw = item.get("expiry_date")
        result.append(
            TemplateReagentPreset(
                kind=ReagentKind(item["kind"]),
                mode=str(item.get("mode", "scan")),
                raw_code=str(item.get("raw_code", "")),
                product_code=str(item.get("product_code", "")),
                batch_no=str(item.get("batch_no", "")),
                expiry_date=date.fromisoformat(str(expiry_raw)) if expiry_raw else None,
                labeled_sensitivity=item.get("labeled_sensitivity"),
            )
        )
    return tuple(result)


def _to_template(row: TemplateRow, items: list[TemplateItemRow]) -> ExperimentTemplate:
    """ORM 行转领域模板。"""
    return ExperimentTemplate(
        template_id=row.template_id,
        name=row.name,
        experiment_type=ExperimentType(row.experiment_type),
        items=tuple(
            TemplateTubeItem(
                tube_no=item.tube_no,
                sample_name=item.sample_name,
                role=TubeRole(item.role),
                dilution_factor=item.dilution_factor,
                spiked_endotoxin=item.spiked_endotoxin,
                lambda_multiple=item.lambda_multiple,
                sample_batch_no=item.sample_batch_no,
            )
            for item in sorted(items, key=lambda item: item.tube_no)
        ),
        created_by=row.created_by,
        created_at=row.created_at,
        reagent_presets=deserialize_reagent_presets(
            json.loads(row.reagent_presets_json) if row.reagent_presets_json else []
        ),
        mvd=row.mvd,
        endotoxin_limit=row.endotoxin_limit,
        incubation_minutes=row.incubation_minutes,
        temperature_target_c=row.temperature_target_c,
    )


class SqlTemplateRepository(TemplateRepository):
    """基于 SQLAlchemy 的模板仓储。"""

    def __init__(self, sessions: SessionProvider) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
        """
        self._sessions = sessions

    def save(self, template: ExperimentTemplate, *, builtin: bool = False) -> None:
        """新增或覆盖模板。

        Args:
            template: 模板。
            builtin: 是否内置模板。
        """
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(TemplateRow, template.template_id)
            if row is None:
                row = TemplateRow(template_id=template.template_id)
                session.add(row)
            row.name = template.name
            row.experiment_type = template.experiment_type.value
            row.created_by = template.created_by
            row.created_at = template.created_at
            row.builtin = builtin
            row.reagent_presets_json = json.dumps(
                serialize_reagent_presets(template.reagent_presets), ensure_ascii=False
            )
            row.mvd = template.mvd
            row.endotoxin_limit = template.endotoxin_limit
            row.incubation_minutes = template.incubation_minutes
            row.temperature_target_c = template.temperature_target_c
            session.execute(
                delete(TemplateItemRow).where(TemplateItemRow.template_id == template.template_id)
            )
            session.flush()
            session.add_all(
                TemplateItemRow(
                    template_id=template.template_id,
                    tube_no=item.tube_no,
                    sample_name=item.sample_name,
                    role=item.role.value,
                    dilution_factor=item.dilution_factor,
                    spiked_endotoxin=item.spiked_endotoxin,
                    lambda_multiple=item.lambda_multiple,
                    sample_batch_no=item.sample_batch_no,
                )
                for item in template.items
            )

    def get(self, template_id: str) -> ExperimentTemplate | None:
        """按标识查询模板。

        Args:
            template_id: 模板标识。

        Returns:
            模板，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.get(TemplateRow, template_id)
            if row is None:
                return None
            items = list(
                session.execute(
                    select(TemplateItemRow).where(TemplateItemRow.template_id == template_id)
                ).scalars()
            )
            return _to_template(row, items)

    def list_all(
        self,
        experiment_type: ExperimentType | None = None,
        *,
        include_hidden: bool = False,
        include_deleted: bool = False,
    ) -> list[ExperimentTemplate]:
        """列出模板，可按试验类型过滤，按标识排序。

        Args:
            experiment_type: 试验类型，None 表示全部。
            include_hidden: 是否包含已隐藏模板。
            include_deleted: 是否包含已软删除模板。

        Returns:
            模板列表。
        """
        return [
            template
            for template, _, _ in self.list_all_with_flags(
                experiment_type,
                include_hidden=include_hidden,
                include_deleted=include_deleted,
            )
        ]

    def list_all_with_flags(
        self,
        experiment_type: ExperimentType | None = None,
        *,
        include_hidden: bool = False,
        include_deleted: bool = False,
    ) -> list[tuple[ExperimentTemplate, bool, bool]]:
        """一次查询返回模板及其 ``(builtin, hidden)`` 标记，仅加载匹配模板的管位明细。"""
        statement = select(TemplateRow).order_by(TemplateRow.template_id)
        if not include_hidden:
            statement = statement.where(TemplateRow.hidden.is_(False))
        if not include_deleted:
            statement = statement.where(TemplateRow.deleted_at.is_(None))
        if experiment_type is not None:
            statement = statement.where(TemplateRow.experiment_type == experiment_type.value)
        with self._sessions() as session:
            rows = list(session.execute(statement).scalars())
            if not rows:
                return []
            ids = [row.template_id for row in rows]
            items = session.execute(
                select(TemplateItemRow).where(TemplateItemRow.template_id.in_(ids))
            ).scalars()
            by_template: dict[str, list[TemplateItemRow]] = {}
            for item in items:
                by_template.setdefault(item.template_id, []).append(item)
            return [
                (_to_template(row, by_template.get(row.template_id, [])), row.builtin, row.hidden)
                for row in rows
            ]

    def set_visibility(
        self,
        template_id: str,
        *,
        hidden: bool | None = None,
        deleted: bool | None = None,
        deleted_at: datetime | None = None,
        deleted_by: str | None = None,
    ) -> None:
        """更新模板的隐藏或软删除标记。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(TemplateRow, template_id)
            if row is None:
                return
            if hidden is not None:
                row.hidden = hidden
            if deleted is True:
                row.deleted_at = deleted_at
                row.deleted_by = deleted_by
            elif deleted is False:
                row.deleted_at = None
                row.deleted_by = None

    def is_builtin(self, template_id: str) -> bool:
        """模板是否为内置模板。

        Args:
            template_id: 模板标识。

        Returns:
            内置返回 True，不存在返回 False。
        """
        with self._sessions() as session:
            row = session.get(TemplateRow, template_id)
            return row is not None and row.builtin

    def is_hidden(self, template_id: str) -> bool:
        """模板当前已隐藏时返回 True。"""
        with self._sessions() as session:
            row = session.get(TemplateRow, template_id)
            return row is not None and row.hidden

    def is_deleted(self, template_id: str) -> bool:
        """自建模板已软删除时返回 True。"""
        with self._sessions() as session:
            row = session.get(TemplateRow, template_id)
            return row is not None and row.deleted_at is not None
