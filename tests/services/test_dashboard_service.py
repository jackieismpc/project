"""工作台服务：待复核计数按 TubeResult.needs_review 统计并与机器判读独立。"""

from __future__ import annotations

from gelinspect.domain.entities import TubeResult
from gelinspect.domain.enums import GelState, Interpretation, TubeAnalysisStatus
from gelinspect.domain.interpretation import GelStateMapping
from gelinspect.domain.state_machine import ExperimentEvent, ExperimentState
from gelinspect.services.dashboard_service import DashboardService
from gelinspect.services.monitor_service import MonitorService
from gelinspect.services.reagent_service import ReagentService
from gelinspect.services.review_service import ReviewService
from tests.services.conftest import NOW, Stack
from tests.services.engine_helpers import ready_experiment
from tests.services.test_monitor_service import _IdleEngine


def test_recent_results_counts_needs_review_independently_of_machine_label(stack: Stack) -> None:
    experiment = ready_experiment(range(1, 4), "EXP-DASH-1")
    for event in (ExperimentEvent.START, ExperimentEvent.ROW_DUE, ExperimentEvent.ROW_CAPTURED):
        experiment.apply(event)
    mapping = GelStateMapping()
    # 1 号管：阳性且需复核
    experiment.record_result(
        TubeResult.from_analysis(
            tube_no=1,
            status=TubeAnalysisStatus.OK,
            state=GelState.FULLY_GELLED,
            mapping=mapping,
            score=0.602,
            review_required=True,
        )
    )
    # 2 号管：阴性且需复核
    experiment.record_result(
        TubeResult.from_analysis(
            tube_no=2,
            status=TubeAnalysisStatus.OK,
            state=GelState.NOT_GELLED,
            mapping=mapping,
            score=0.598,
            review_required=True,
        )
    )
    # 3 号管：空管阴性，无需复核
    experiment.record_result(
        TubeResult.from_analysis(
            tube_no=3,
            status=TubeAnalysisStatus.GEL_MISSING,
            state=GelState.NOT_GELLED,
            mapping=mapping,
            review_required=False,
            message="未检测到凝胶，判为阴性",
        )
    )
    experiment.apply(ExperimentEvent.ALL_ANALYZED_NEEDS_REVIEW)
    stack.database.experiments.save(experiment)

    monitor = MonitorService(stack.auth, stack.database, _IdleEngine())
    reagents = ReagentService(stack.auth, stack.database, clock=lambda: NOW)
    dashboard = DashboardService(stack.auth, stack.database, monitor, reagents)

    analyst = stack.login("analyst")
    rows = dashboard.recent_results(analyst)
    assert len(rows) == 1
    assert rows[0].state is ExperimentState.PENDING_REVIEW
    assert rows[0].positives == 1
    assert rows[0].negatives == 2
    assert rows[0].pending == 2

    reviews = ReviewService(stack.auth, stack.database, clock=lambda: NOW)
    reviews.review_tube(analyst, "EXP-DASH-1", 1, Interpretation.POSITIVE, "确认阳性")
    reviews.review_tube(analyst, "EXP-DASH-1", 2, Interpretation.NEGATIVE, "确认阴性")

    rows_after = dashboard.recent_results(analyst)
    assert rows_after[0].state is ExperimentState.COMPLETED
    assert rows_after[0].positives == 1
    assert rows_after[0].negatives == 2
    assert rows_after[0].pending == 0


def test_running_returns_none_once_experiment_reaches_finished_state(stack: Stack) -> None:
    """试验已进入待复核/已完成，但引擎线程仍在收尾期间，工作台不应再显示为进行中。"""

    class _TeardownEngine(_IdleEngine):
        def __init__(self, active_id: str) -> None:
            self._active_id = active_id

        @property
        def active_experiment_id(self) -> str | None:
            return self._active_id

    experiment = ready_experiment(range(1, 3), "EXP-DASH-TEARDOWN")
    for event in (ExperimentEvent.START, ExperimentEvent.ROW_DUE, ExperimentEvent.ROW_CAPTURED):
        experiment.apply(event)
    mapping = GelStateMapping()
    for tube_no in (1, 2):
        experiment.record_result(
            TubeResult.from_analysis(
                tube_no=tube_no,
                status=TubeAnalysisStatus.OK,
                state=GelState.FULLY_GELLED,
                mapping=mapping,
                score=0.60,
                review_required=True,
            )
        )
    experiment.apply(ExperimentEvent.ALL_ANALYZED_NEEDS_REVIEW)
    stack.database.experiments.save(experiment)

    monitor = MonitorService(stack.auth, stack.database, _TeardownEngine("EXP-DASH-TEARDOWN"))
    reagents = ReagentService(stack.auth, stack.database, clock=lambda: NOW)
    dashboard = DashboardService(stack.auth, stack.database, monitor, reagents)

    analyst = stack.login("analyst")
    assert dashboard.running(analyst) is None
