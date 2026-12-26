"""试验仓储：试验聚合、管位安排、试剂批次、单管结果与历史查询。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gelinspect.domain.conclusions import (
    ExperimentConclusion,
    conclusion_from_payload,
    conclusion_payload,
)
from gelinspect.domain.entities import (
    Experiment,
    FeatureValue,
    ReagentBatch,
    Sample,
    TubeAssignment,
    TubeResult,
    TubeReview,
)
from gelinspect.domain.enums import (
    ConclusionVerdict,
    ExperimentType,
    GelState,
    Interpretation,
    ReagentKind,
    ReviewStatus,
    TubeAnalysisStatus,
    TubeRole,
)
from gelinspect.domain.state_machine import ExperimentState
from gelinspect.domain.templates import ExperimentTemplate, TemplateTubeItem
from gelinspect.infrastructure.db.media_paths import MediaPaths
from gelinspect.infrastructure.db.models import (
    ExperimentConclusionRow,
    ExperimentRow,
    ReagentBatchRow,
    ReportRow,
    TubeAssignmentRow,
    TubeResultRow,
)
from gelinspect.infrastructure.db.repositories._common import (
    SessionProvider,
    count_where,
    page_of,
    translate_lock_errors,
)
from gelinspect.infrastructure.db.repositories.templates import (
    deserialize_reagent_presets,
    serialize_reagent_presets,
)
from gelinspect.interfaces.storage import (
    DuplicateError,
    ExperimentQuery,
    ExperimentRepository,
    ExperimentSummary,
    NotFoundError,
    Page,
    PageRequest,
    StateConflictError,
)


def _features_from_json(raw: dict[str, Any]) -> dict[str, FeatureValue]:
    """JSON 中的二元数值数组还原为元组（质心坐标）。"""
    return {
        key: (
            (float(value[0]), float(value[1]))
            if isinstance(value, list)
            and len(value) == 2
            and all(isinstance(v, int | float) and not isinstance(v, bool) for v in value)
            else value
        )
        for key, value in raw.items()
    }


def _template_payload(template: ExperimentTemplate | None) -> dict[str, Any] | None:
    """把试验模板快照转为 JSON 可保存的结构。"""
    if template is None:
        return None
    return {
        "template_id": template.template_id,
        "name": template.name,
        "experiment_type": template.experiment_type.value,
        "created_by": template.created_by,
        "created_at": template.created_at.isoformat() if template.created_at else None,
        "items": [
            {
                "tube_no": item.tube_no,
                "sample_name": item.sample_name,
                "role": item.role.value,
                "dilution_factor": item.dilution_factor,
                "spiked_endotoxin": item.spiked_endotoxin,
                "lambda_multiple": item.lambda_multiple,
                "sample_batch_no": item.sample_batch_no,
            }
            for item in template.items
        ],
        "reagent_presets": serialize_reagent_presets(template.reagent_presets),
        "mvd": template.mvd,
        "endotoxin_limit": template.endotoxin_limit,
        "incubation_minutes": template.incubation_minutes,
        "temperature_target_c": template.temperature_target_c,
    }


def _template_from_payload(raw: dict[str, Any] | None) -> ExperimentTemplate | None:
    """从 JSON 结构还原试验创建时的模板快照。"""
    if raw is None:
        return None
    return ExperimentTemplate(
        template_id=str(raw["template_id"]),
        name=str(raw["name"]),
        experiment_type=ExperimentType(raw["experiment_type"]),
        created_by=raw.get("created_by"),
        created_at=(datetime.fromisoformat(raw["created_at"]) if raw.get("created_at") else None),
        items=tuple(
            TemplateTubeItem(
                tube_no=int(item["tube_no"]),
                sample_name=str(item["sample_name"]),
                role=TubeRole(item["role"]),
                dilution_factor=item.get("dilution_factor"),
                spiked_endotoxin=item.get("spiked_endotoxin"),
                lambda_multiple=item.get("lambda_multiple"),
                sample_batch_no=str(item.get("sample_batch_no", "")),
            )
            for item in raw["items"]
        ),
        reagent_presets=deserialize_reagent_presets(raw.get("reagent_presets")),
        mvd=raw.get("mvd"),
        endotoxin_limit=raw.get("endotoxin_limit"),
        incubation_minutes=float(raw.get("incubation_minutes", 60.0)),
        temperature_target_c=float(raw.get("temperature_target_c", 37.0)),
    )


def _result_row(
    experiment_id: str, result: TubeResult, paths: MediaPaths | None = None
) -> TubeResultRow:
    """领域单管结果转 ORM 行；特征里的媒体路径按数据目录存成相对路径。"""
    features = dict(result.features) if paths is None else paths.normalize_features(result.features)
    return TubeResultRow(
        experiment_id=experiment_id,
        tube_no=result.tube_no,
        analysis_status=result.analysis_status.value,
        gel_state=None if result.gel_state is None else result.gel_state.value,
        auto_interpretation=result.auto_interpretation.value,
        review_status=result.review_status.value,
        score=result.score,
        confidence=result.confidence,
        features=features,
        model_version=result.model_version,
        config_version=result.config_version,
        elapsed_ms=result.elapsed_ms,
        message=result.message,
        reviewed_interpretation=(
            None if result.reviewed_interpretation is None else result.reviewed_interpretation.value
        ),
        reviewed_by=result.reviewed_by,
        reviewed_at=result.reviewed_at,
        review_note=result.review_note,
        review_history=[
            {
                "interpretation": item.interpretation.value,
                "reviewed_by": item.reviewed_by,
                "reviewed_at": item.reviewed_at.isoformat(),
                "reason": item.reason,
            }
            for item in result.review_history
        ],
    )


def _to_result(row: TubeResultRow) -> TubeResult:
    """ORM 行转领域单管结果。"""
    return TubeResult(
        tube_no=row.tube_no,
        analysis_status=TubeAnalysisStatus(row.analysis_status),
        gel_state=None if row.gel_state is None else GelState(row.gel_state),
        auto_interpretation=Interpretation(row.auto_interpretation),
        review_status=ReviewStatus(row.review_status),
        score=row.score,
        confidence=row.confidence,
        features=_features_from_json(row.features),
        model_version=row.model_version,
        config_version=row.config_version,
        message=row.message,
        reviewed_interpretation=(
            None
            if row.reviewed_interpretation is None
            else Interpretation(row.reviewed_interpretation)
        ),
        reviewed_by=row.reviewed_by,
        reviewed_at=row.reviewed_at,
        review_note=row.review_note,
        review_history=tuple(
            TubeReview(
                Interpretation(item["interpretation"]),
                str(item["reviewed_by"]),
                datetime.fromisoformat(str(item["reviewed_at"])),
                str(item["reason"]),
            )
            for item in (row.review_history or [])
        ),
        elapsed_ms=row.elapsed_ms,
    )


def _to_assignment(row: TubeAssignmentRow) -> TubeAssignment:
    """ORM 行转领域管位安排。"""
    return TubeAssignment(
        tube_no=row.tube_no,
        sample=Sample(
            sample_id=row.sample_id,
            name=row.sample_name,
            serial_no=row.sample_serial_no,
            batch_no=row.sample_batch_no,
        ),
        role=TubeRole(row.role),
        dilution_factor=row.dilution_factor,
        spiked_endotoxin=row.spiked_endotoxin,
    )


def _to_reagent(row: ReagentBatchRow) -> ReagentBatch:
    """ORM 行转领域试剂批次。"""
    return ReagentBatch(
        kind=ReagentKind(row.kind),
        batch_no=row.batch_no,
        expiry_date=row.expiry_date,
        registered=row.registered,
        labeled_sensitivity=row.labeled_sensitivity,
    )


def _write_conclusion(
    session: Session, experiment_id: str, conclusion: ExperimentConclusion
) -> None:
    """写入结论，覆盖这个试验已有的一行。"""
    if conclusion.computed_at is None:
        raise ValueError("只有已经固化（带计算时间）的结论才能入库")
    session.execute(
        delete(ExperimentConclusionRow).where(
            ExperimentConclusionRow.experiment_id == experiment_id
        )
    )
    session.add(
        ExperimentConclusionRow(
            experiment_id=experiment_id,
            verdict=conclusion.verdict.value,
            value=conclusion.value,
            rule_version=conclusion.rule_version,
            labeled_sensitivity=conclusion.labeled_sensitivity,
            computed_at=conclusion.computed_at,
            payload=conclusion_payload(conclusion),
        )
    )


def _to_conclusion(
    experiment_type: ExperimentType, row: ExperimentConclusionRow
) -> ExperimentConclusion:
    """ORM 行还原结论，不重新计算。"""
    return conclusion_from_payload(
        experiment_type=experiment_type,
        verdict=ConclusionVerdict(row.verdict),
        value=row.value,
        rule_version=row.rule_version,
        labeled_sensitivity=row.labeled_sensitivity,
        computed_at=row.computed_at,
        payload=row.payload,
    )


def _upsert_results(
    session: Session,
    experiment_id: str,
    results: Sequence[TubeResult],
    paths: MediaPaths | None = None,
) -> None:
    """覆盖写入一批单管结果。"""
    tube_nos = [result.tube_no for result in results]
    if not tube_nos:
        return
    session.execute(
        delete(TubeResultRow).where(
            TubeResultRow.experiment_id == experiment_id, TubeResultRow.tube_no.in_(tube_nos)
        )
    )
    session.add_all(_result_row(experiment_id, result, paths) for result in results)


def _filters(query: ExperimentQuery) -> list[ColumnElement[bool]]:
    """把历史查询条件转成过滤表达式。"""
    filters: list[ColumnElement[bool]] = []
    if query.experiment_type is not None:
        filters.append(ExperimentRow.experiment_type == query.experiment_type.value)
    if query.start is not None:
        filters.append(ExperimentRow.created_at >= query.start)
    if query.end is not None:
        filters.append(ExperimentRow.created_at < query.end)
    if query.max_created_at is not None:
        filters.append(ExperimentRow.created_at <= query.max_created_at)
    if query.state is not None:
        filters.append(ExperimentRow.state == query.state.value)
    if query.operator is not None:
        filters.append(ExperimentRow.operator == query.operator)
    if query.batch_no is not None:
        filters.append(
            or_(
                exists().where(
                    ReagentBatchRow.experiment_id == ExperimentRow.experiment_id,
                    ReagentBatchRow.batch_no == query.batch_no,
                ),
                exists().where(
                    TubeAssignmentRow.experiment_id == ExperimentRow.experiment_id,
                    TubeAssignmentRow.sample_batch_no == query.batch_no,
                ),
            )
        )
    if query.sample_batch is not None:
        filters.append(
            exists().where(
                TubeAssignmentRow.experiment_id == ExperimentRow.experiment_id,
                TubeAssignmentRow.sample_batch_no == query.sample_batch,
            )
        )
    for kind, batch in (
        (ReagentKind.LAL_REAGENT, query.lal_batch),
        (ReagentKind.WATER, query.water_batch),
        (ReagentKind.ENDOTOXIN, query.endotoxin_batch),
    ):
        if batch is not None:
            filters.append(
                exists().where(
                    ReagentBatchRow.experiment_id == ExperimentRow.experiment_id,
                    ReagentBatchRow.kind == kind.value,
                    ReagentBatchRow.batch_no == batch,
                )
            )
    return filters


class SqlExperimentRepository(ExperimentRepository):
    """基于 SQLAlchemy 的试验仓储。"""

    def __init__(self, sessions: SessionProvider, data_dir: Path | None = None) -> None:
        """记录会话提供者。

        Args:
            sessions: 返回事务会话上下文的可调用对象。
            data_dir: 单管特征里媒体路径的基准目录。
        """
        self._sessions = sessions
        self._paths = MediaPaths(data_dir)

    def save(self, experiment: Experiment, *, insert_only: bool = False) -> None:
        """新增或整体覆盖试验（含管位安排、试剂批次和单管结果）。

        在一个事务内完成；已有的子记录先删除再写入。

        Args:
            experiment: 试验聚合。
            insert_only: 为 True 时仅允许新增；若试验标识已存在则抛出 :class:`DuplicateError`。
        """
        try:
            with translate_lock_errors(), self._sessions() as session:
                row = session.get(ExperimentRow, experiment.experiment_id)
                if row is None:
                    row = ExperimentRow(experiment_id=experiment.experiment_id)
                    session.add(row)
                elif insert_only:
                    raise DuplicateError(f"试验已存在：{experiment.experiment_id}")
                row.experiment_type = experiment.experiment_type.value
                row.template_id = experiment.template_id
                row.instrument_no = experiment.instrument_no
                row.operator = experiment.operator
                row.created_at = experiment.created_at
                row.state = experiment.state.value
                row.measured_sensitivity = experiment.measured_sensitivity
                row.mvd = experiment.mvd
                row.endotoxin_limit = experiment.endotoxin_limit
                row.incubation_minutes = experiment.incubation_minutes
                row.temperature_target_c = experiment.temperature_target_c
                row.signed_by = experiment.signed_by
                row.signed_at = experiment.signed_at
                row.completed_at = experiment.completed_at
                row.layout_confirmed = experiment.layout_confirmed
                row.template_snapshot = _template_payload(experiment.template_snapshot)
                session.flush()
                for table in (TubeAssignmentRow, ReagentBatchRow, TubeResultRow):
                    session.execute(delete(table).where(table.experiment_id == row.experiment_id))
                if experiment.conclusion is not None:
                    _write_conclusion(session, experiment.experiment_id, experiment.conclusion)
                session.add_all(
                    TubeAssignmentRow(
                        experiment_id=experiment.experiment_id,
                        tube_no=a.tube_no,
                        sample_id=a.sample.sample_id,
                        sample_name=a.sample.name,
                        sample_serial_no=a.sample.serial_no,
                        sample_batch_no=a.sample.batch_no,
                        role=a.role.value,
                        dilution_factor=a.dilution_factor,
                        spiked_endotoxin=a.spiked_endotoxin,
                    )
                    for a in experiment.assignments
                )
                session.add_all(
                    ReagentBatchRow(
                        experiment_id=experiment.experiment_id,
                        kind=b.kind.value,
                        batch_no=b.batch_no,
                        expiry_date=b.expiry_date,
                        position=position,
                        registered=b.registered,
                        labeled_sensitivity=b.labeled_sensitivity,
                    )
                    for position, b in enumerate(experiment.reagents)
                )
                session.add_all(
                    _result_row(experiment.experiment_id, result, self._paths)
                    for result in experiment.results.values()
                )
        except IntegrityError as error:
            raise DuplicateError(f"试验已存在：{experiment.experiment_id}") from error

    def create(self, experiment: Experiment) -> None:
        """仅新增试验，标识已存在时抛出 :class:`DuplicateError`。"""
        self.save(experiment, insert_only=True)

    def save_results(self, experiment_id: str, results: Sequence[TubeResult]) -> None:
        """新增或覆盖若干单管结果，供试验引擎按排写入。

        Args:
            experiment_id: 试验标识。
            results: 单管结果。

        Raises:
            NotFoundError: 试验不存在。
        """
        with translate_lock_errors(), self._sessions() as session:
            if session.get(ExperimentRow, experiment_id) is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            _upsert_results(session, experiment_id, results, self._paths)

    def update_assignments(self, experiment_id: str, assignments: Sequence[TubeAssignment]) -> None:
        """更新试验中指定管位的样品名称、序列号、批号、稀释倍数和外加内毒素。"""
        with translate_lock_errors(), self._sessions() as session:
            if session.get(ExperimentRow, experiment_id) is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            if not assignments:
                return
            tube_nos = [item.tube_no for item in assignments]
            rows = session.scalars(
                select(TubeAssignmentRow).where(
                    TubeAssignmentRow.experiment_id == experiment_id,
                    TubeAssignmentRow.tube_no.in_(tube_nos),
                )
            ).all()
            by_tube = {row.tube_no: row for row in rows}
            for item in assignments:
                row = by_tube.get(item.tube_no)
                if row is None:
                    raise NotFoundError(f"试验 {experiment_id} 不存在管号 {item.tube_no}")
                row.sample_name = item.sample.name
                row.sample_serial_no = item.sample.serial_no
                row.sample_batch_no = item.sample.batch_no
                row.dilution_factor = item.dilution_factor
                row.spiked_endotoxin = item.spiked_endotoxin

    def record_completion(
        self,
        experiment_id: str,
        *,
        completed_at: datetime,
    ) -> None:
        """写入完成时间，与“已完成”状态在同一事务调用。

        Args:
            experiment_id: 试验标识。
            completed_at: 完成时间。

        Raises:
            NotFoundError: 试验不存在。
        """
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(ExperimentRow, experiment_id)
            if row is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            row.completed_at = completed_at

    def update_state(
        self,
        experiment_id: str,
        state: ExperimentState,
        *,
        expected: ExperimentState | None = None,
    ) -> None:
        """只更新试验状态，不触碰子记录。

        Args:
            experiment_id: 试验标识。
            state: 新状态。
            expected: 预期的当前状态，不为 None 时做比较后更新。

        Raises:
            NotFoundError: 试验不存在。
            StateConflictError: 当前状态与 ``expected`` 不符。
        """
        statement = update(ExperimentRow).where(ExperimentRow.experiment_id == experiment_id)
        if expected is not None:
            statement = statement.where(ExperimentRow.state == expected.value)
        with translate_lock_errors(), self._sessions() as session:
            result = cast("CursorResult[Any]", session.execute(statement.values(state=state.value)))
            if result.rowcount == 0:
                if session.get(ExperimentRow, experiment_id) is None:
                    raise NotFoundError(f"试验不存在：{experiment_id}")
                raise StateConflictError(
                    f"试验 {experiment_id} 的状态不是预期的 {expected}，可能已被其他操作修改"
                )

    def record_signature(self, experiment_id: str, *, signed_by: str, signed_at: datetime) -> None:
        """写入签署人和签署时间，与“已签署”状态在同一事务调用。

        Args:
            experiment_id: 试验标识。
            signed_by: 签署人用户名。
            signed_at: 签署时间。

        Raises:
            NotFoundError: 试验不存在。
        """
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(ExperimentRow, experiment_id)
            if row is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            row.signed_by = signed_by
            row.signed_at = signed_at

    def clear_signature(self, experiment_id: str) -> None:
        """清空试验的当前签署人和签署时间（取消签署时使用）。"""
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(ExperimentRow, experiment_id)
            if row is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            row.signed_by = None
            row.signed_at = None

    def update_limits(
        self, experiment_id: str, *, mvd: float | None, endotoxin_limit: float | None
    ) -> None:
        """只更新 MVD 和内毒素限值，已签署的试验拒绝改动。

        Args:
            experiment_id: 试验标识。
            mvd: 最大有效稀释倍数，None 表示清空。
            endotoxin_limit: 内毒素限值，None 表示清空。

        Raises:
            NotFoundError: 试验不存在。
            StateConflictError: 试验已签署，内容已锁定。
        """
        with translate_lock_errors(), self._sessions() as session:
            row = session.get(ExperimentRow, experiment_id)
            if row is None:
                raise NotFoundError(f"试验不存在：{experiment_id}")
            if row.state == ExperimentState.SIGNED.value:
                raise StateConflictError(f"试验 {experiment_id} 已签署，MVD 和限值不能再修改")
            row.mvd = mvd
            row.endotoxin_limit = endotoxin_limit

    def latest_analyzer_versions(self) -> tuple[str, str] | None:
        """最近一个有算法结果的试验所用的模型版本和配置版本。

        Returns:
            ``(模型版本, 配置版本)``，没有任何算法结果时为 None。
        """
        with self._sessions() as session:
            found = session.execute(
                select(TubeResultRow.model_version, TubeResultRow.config_version)
                .join(ExperimentRow, ExperimentRow.experiment_id == TubeResultRow.experiment_id)
                .where(TubeResultRow.model_version.is_not(None))
                .order_by(ExperimentRow.created_at.desc())
                .limit(1)
            ).first()
        if found is None or found[0] is None:
            return None
        return found[0], found[1] or ""

    def get(self, experiment_id: str) -> Experiment | None:
        """按标识加载完整试验。

        Args:
            experiment_id: 试验标识。

        Returns:
            试验聚合，不存在时为 None。
        """
        with self._sessions() as session:
            row = session.get(ExperimentRow, experiment_id)
            if row is None:
                return None
            assignments = session.execute(
                select(TubeAssignmentRow)
                .where(TubeAssignmentRow.experiment_id == experiment_id)
                .order_by(TubeAssignmentRow.tube_no)
            ).scalars()
            reagents = session.execute(
                select(ReagentBatchRow)
                .where(ReagentBatchRow.experiment_id == experiment_id)
                .order_by(ReagentBatchRow.position)
            ).scalars()
            results = session.execute(
                select(TubeResultRow).where(TubeResultRow.experiment_id == experiment_id)
            ).scalars()
            experiment_type = ExperimentType(row.experiment_type)
            conclusion = session.get(ExperimentConclusionRow, experiment_id)
            return Experiment(
                experiment_id=row.experiment_id,
                experiment_type=experiment_type,
                template_id=row.template_id,
                instrument_no=row.instrument_no,
                operator=row.operator,
                created_at=row.created_at,
                assignments=tuple(_to_assignment(a) for a in assignments),
                reagents=tuple(_to_reagent(r) for r in reagents),
                state=ExperimentState(row.state),
                results={r.tube_no: _to_result(r) for r in results},
                measured_sensitivity=row.measured_sensitivity,
                mvd=row.mvd,
                endotoxin_limit=row.endotoxin_limit,
                incubation_minutes=row.incubation_minutes,
                temperature_target_c=row.temperature_target_c,
                signed_by=row.signed_by,
                signed_at=row.signed_at,
                layout_confirmed=row.layout_confirmed,
                template_snapshot=_template_from_payload(row.template_snapshot),
                completed_at=row.completed_at,
                conclusion=(
                    None if conclusion is None else _to_conclusion(experiment_type, conclusion)
                ),
            )

    def latest_created_at(self) -> datetime | None:
        """最新试验的创建时间。

        Returns:
            创建时间；没有试验时为 None。
        """
        with self._sessions() as session:
            return session.scalar(select(func.max(ExperimentRow.created_at)))

    def query(self, query: ExperimentQuery, page: PageRequest) -> Page[ExperimentSummary]:
        """分页查询历史试验，按创建时间倒序。

        Args:
            query: 查询条件。
            page: 分页请求。

        Returns:
            一页试验摘要。
        """
        filters = _filters(query)
        tube_count = (
            select(func.count())
            .where(TubeAssignmentRow.experiment_id == ExperimentRow.experiment_id)
            .scalar_subquery()
        )
        statement = page_of(
            select(ExperimentRow, tube_count)
            .where(*filters)
            .order_by(ExperimentRow.created_at.desc(), ExperimentRow.experiment_id.desc()),
            page,
        )
        with self._sessions() as session:
            total = count_where(session, ExperimentRow, filters)
            rows = list(session.execute(statement).all())
            exp_ids = [row.experiment_id for row, _ in rows]
            reagents_by_exp: dict[str, list[str]] = {eid: [] for eid in exp_ids}
            samples_by_exp: dict[str, list[str]] = {eid: [] for eid in exp_ids}
            signed_exps: set[str] = set()
            if exp_ids:
                for eid, batch_no in session.execute(
                    select(ReagentBatchRow.experiment_id, ReagentBatchRow.batch_no)
                    .where(ReagentBatchRow.experiment_id.in_(exp_ids))
                    .order_by(ReagentBatchRow.position)
                ).all():
                    if batch_no and batch_no not in reagents_by_exp[eid]:
                        reagents_by_exp[eid].append(batch_no)
                for eid, sample_batch in session.execute(
                    select(TubeAssignmentRow.experiment_id, TubeAssignmentRow.sample_batch_no)
                    .where(
                        TubeAssignmentRow.experiment_id.in_(exp_ids),
                        TubeAssignmentRow.sample_batch_no.is_not(None),
                        TubeAssignmentRow.sample_batch_no != "",
                    )
                    .order_by(TubeAssignmentRow.tube_no)
                ).all():
                    if sample_batch and sample_batch not in samples_by_exp[eid]:
                        samples_by_exp[eid].append(sample_batch)
                signed_exps = {
                    eid
                    for eid in session.execute(
                        select(ReportRow.experiment_id).where(
                            ReportRow.experiment_id.in_(exp_ids),
                            ReportRow.signed.is_(True),
                            ReportRow.revoked_at.is_(None),
                        )
                    ).scalars()
                    if eid is not None
                }
            items = tuple(
                ExperimentSummary(
                    experiment_id=row.experiment_id,
                    experiment_type=ExperimentType(row.experiment_type),
                    template_id=row.template_id,
                    instrument_no=row.instrument_no,
                    operator=row.operator,
                    created_at=row.created_at,
                    state=ExperimentState(row.state),
                    tube_count=int(count),
                    signed_by=row.signed_by,
                    signed_at=row.signed_at,
                    completed_at=row.completed_at,
                    sample_batches=tuple(samples_by_exp[row.experiment_id]),
                    reagent_batches=tuple(reagents_by_exp[row.experiment_id]),
                    has_signed_report=(
                        row.experiment_id in signed_exps
                        or row.state == ExperimentState.SIGNED.value
                    ),
                )
                for row, count in rows
            )
        return Page(items=items, total=total, request=page)

    def distinct_batch_options(
        self,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """轻量返回历史记录筛选用的去重批号集合 ``(样品, 鲎试剂, 缓冲液/水, 内毒素)``。"""
        with self._sessions() as session:
            sample_rows = session.execute(
                select(TubeAssignmentRow.sample_batch_no)
                .where(
                    TubeAssignmentRow.sample_batch_no.is_not(None),
                    TubeAssignmentRow.sample_batch_no != "",
                )
                .distinct()
            ).scalars()
            reagent_rows = session.execute(
                select(ReagentBatchRow.kind, ReagentBatchRow.batch_no)
                .where(ReagentBatchRow.batch_no != "")
                .distinct()
            ).all()
        samples = tuple(sorted({cleaned for v in sample_rows if (cleaned := str(v or "").strip())}))
        lal: set[str] = set()
        water: set[str] = set()
        endotoxin: set[str] = set()
        for kind_str, batch_no in reagent_rows:
            cleaned = str(batch_no or "").strip()
            if not cleaned:
                continue
            if kind_str == ReagentKind.LAL_REAGENT.value:
                lal.add(cleaned)
            elif kind_str == ReagentKind.WATER.value:
                water.add(cleaned)
            elif kind_str == ReagentKind.ENDOTOXIN.value:
                endotoxin.add(cleaned)
        return samples, tuple(sorted(lal)), tuple(sorted(water)), tuple(sorted(endotoxin))

    def report_list_batches(
        self, experiment_ids: Sequence[str]
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, dict[ReagentKind, str]]]:
        """批量查询指定试验的样品批号与试剂批号（按种类），避免 N+1。"""
        ids = list(dict.fromkeys(experiment_ids))
        if not ids:
            return {}, {}
        samples_map: dict[str, set[str]] = {}
        reagents_map: dict[str, dict[ReagentKind, str]] = {}
        with self._sessions() as session:
            for exp_id, batch_no in session.execute(
                select(TubeAssignmentRow.experiment_id, TubeAssignmentRow.sample_batch_no).where(
                    TubeAssignmentRow.experiment_id.in_(ids),
                    TubeAssignmentRow.sample_batch_no.is_not(None),
                    TubeAssignmentRow.sample_batch_no != "",
                )
            ).all():
                samples_map.setdefault(str(exp_id), set()).add(str(batch_no))
            for exp_id, kind_str, batch_no in session.execute(
                select(
                    ReagentBatchRow.experiment_id,
                    ReagentBatchRow.kind,
                    ReagentBatchRow.batch_no,
                )
                .where(ReagentBatchRow.experiment_id.in_(ids))
                .order_by(ReagentBatchRow.position)
            ).all():
                try:
                    kind = ReagentKind(kind_str)
                except ValueError:
                    continue
                reagents_map.setdefault(str(exp_id), {}).setdefault(kind, str(batch_no))
        return (
            {exp_id: tuple(sorted(vals)) for exp_id, vals in samples_map.items()},
            reagents_map,
        )

    def tube_result_counts(
        self, experiment_ids: Sequence[str]
    ) -> dict[str, tuple[int, int, int, int]]:
        """批量统计指定试验的 ``(阳性数, 阴性数, 待复核数, 总结果数)``，避免 N+1。"""
        ids = list(dict.fromkeys(experiment_ids))
        if not ids:
            return {}
        counts: dict[str, list[int]] = {exp_id: [0, 0, 0, 0] for exp_id in ids}
        with self._sessions() as session:
            rows = session.execute(
                select(
                    TubeResultRow.experiment_id,
                    TubeResultRow.auto_interpretation,
                    TubeResultRow.reviewed_interpretation,
                    TubeResultRow.review_status,
                ).where(TubeResultRow.experiment_id.in_(ids))
            ).all()
        pos_val = Interpretation.POSITIVE.value
        neg_val = Interpretation.NEGATIVE.value
        pend_interp = Interpretation.PENDING_REVIEW.value
        pend_status = ReviewStatus.PENDING.value
        for exp_id, auto_interp, rev_interp, rev_status in rows:
            bucket = counts[str(exp_id)]
            final = rev_interp or auto_interp
            if final == pos_val:
                bucket[0] += 1
            elif final == neg_val:
                bucket[1] += 1
            if rev_status == pend_status or final == pend_interp:
                bucket[2] += 1
            bucket[3] += 1
        return {exp_id: (b[0], b[1], b[2], b[3]) for exp_id, b in counts.items()}
