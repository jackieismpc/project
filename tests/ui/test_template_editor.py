"""模板编辑器保留稀疏的物理管号。"""

from pytestqt.qtbot import QtBot

from gelinspect.domain.enums import VISIBLE_EXPERIMENT_TYPES, ExperimentType
from gelinspect.services.template_service import (
    TemplateDraft,
    TemplateItemInput,
    build_template_config,
)
from gelinspect.ui.pages.template_editor import COL_NO, COL_SAMPLE, TemplateEditorDialog


def test_sparse_tube_numbers_survive_edit_delete_and_add(qtbot: QtBot) -> None:
    initial = TemplateDraft(
        "快照模板",
        ExperimentType.LIMIT,
        (TemplateItemInput("A"), TemplateItemInput("B")),
        tube_numbers=(17, 25),
    )
    dialog = TemplateEditorDialog(
        lambda draft: build_template_config("test-template", draft), initial=initial
    )
    qtbot.addWidget(dialog)

    assert [dialog.table.cell_text(row, COL_NO) for row in range(2)] == ["17", "25"]
    assert dialog.draft().tube_numbers == (17, 25)

    dialog.table.selectRow(0)
    dialog._remove_row()
    assert dialog.table.cell_text(0, COL_SAMPLE) == "B"
    assert dialog.draft().tube_numbers == (25,)

    dialog._add_row()
    result = dialog.draft()
    assert result.tube_numbers == (25, 26)
    assert [dialog.table.cell_text(row, COL_NO) for row in range(2)] == ["25", "26"]


def test_type_box_excludes_general_and_falls_back_for_legacy_draft(qtbot: QtBot) -> None:
    legacy = TemplateDraft(
        "旧通用模板",
        ExperimentType.GENERAL,
        (TemplateItemInput("样品"),),
    )
    dialog = TemplateEditorDialog(
        lambda draft: build_template_config("test-template", draft),
        initial=legacy,
        editing=True,
    )
    qtbot.addWidget(dialog)

    options = [dialog.type_box.itemData(i) for i in range(dialog.type_box.count())]
    assert options == [kind.value for kind in VISIBLE_EXPERIMENT_TYPES]
    assert ExperimentType.GENERAL.value not in options
    assert dialog.type_box.currentIndex() >= 0
    assert dialog.draft().experiment_type is ExperimentType.LIMIT
