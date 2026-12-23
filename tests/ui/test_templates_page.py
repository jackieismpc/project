"""模板管理页：无预置内置模板，具备权限用户新建、复制、编辑与删除自定义模板，写审计。"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from gelinspect.app_context import AppContext
from gelinspect.domain.enums import AuditAction, ExperimentType, TubeRole
from gelinspect.domain.templates import BUILTIN_TEMPLATES
from gelinspect.interfaces.storage import AuditQuery, PageRequest
from gelinspect.services.template_service import TemplateDraft, TemplateItemInput
from gelinspect.ui.main_window import MainWindow
from gelinspect.ui.pages.new_experiment import NewExperimentPage
from gelinspect.ui.pages.template_editor import (
    COL_DILUTION,
    COL_ROLE,
    COL_SAMPLE,
    COL_SPIKE,
    TemplateEditorDialog,
)
from gelinspect.ui.pages.templates_page import TemplatesPage
from tests.ui.conftest import DEMO_PASSWORDS, settle, sign_in
from tests.ui.wizard_helpers import click

SENSITIVITY = BUILTIN_TEMPLATES[ExperimentType.SENSITIVITY_CONFIRMATION]


def open_templates(app: QApplication, win: MainWindow, username: str) -> TemplatesPage:
    sign_in(app, win, username)
    assert win.navigate("templates")
    page = win.page("templates")
    assert isinstance(page, TemplatesPage)
    settle(app)
    return page


def names(page: TemplatesPage) -> list[str]:
    return [i.template.name for i in page._infos]


def audit(context: AppContext) -> list[str]:
    result = context.database.audit.query(
        AuditQuery(action=AuditAction.TEMPLATE_CHANGED), PageRequest(limit=200)
    )
    return [r.event.detail for r in sorted(result.items, key=lambda r: r.seq)]


def select_row(app: QApplication, page: TemplatesPage, name: str) -> None:
    row = names(page).index(name)
    page.list_table.view.selectRow(row)
    settle(app)
    assert page.selected() is not None and page.selected().template.name == name  # type: ignore[union-attr]


def fake_dialog(
    monkeypatch: pytest.MonkeyPatch,
    edit: object,
    *,
    record: list[TemplateEditorDialog] | None = None,
) -> None:
    """替换对话框的 exec：先让 ``edit`` 改控件，再点“保存”。"""

    def run(self: TemplateEditorDialog) -> int:
        if record is not None:
            record.append(self)
        edit(self)  # type: ignore[operator]
        self.save_button.click()
        return int(self.result())

    monkeypatch.setattr(TemplateEditorDialog, "exec", run)


def test_starts_empty_without_builtin_templates_or_source_or_hide_button(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    page = open_templates(qapp, window, "admin")
    assert page.list_table.model.rows == []
    assert [c.key for c in page.list_table.model.columns] == [
        "name",
        "type",
        "count",
        "created_by",
        "created_at",
    ]
    assert all(not c.align_right for c in page.list_table.model.columns)
    assert not hasattr(page, "lifecycle_button")
    assert page.detail_table.row_count() == 0

    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    app_context.templates.create_template(
        admin,
        TemplateDraft(
            "限度试验",
            ExperimentType.LIMIT,
            [TemplateItemInput(f"供试品{i}", TubeRole.SAMPLE) for i in range(1, 5)],
        ),
    )
    page.refresh()
    assert [r["name"] for r in page.list_table.model.rows] == ["限度试验"]
    assert page.detail_table.row_count() == 4


def test_selected_template_can_be_sent_to_new_experiment(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    app_context.templates.create_template(
        admin,
        TemplateDraft(
            "限度试验",
            ExperimentType.LIMIT,
            [TemplateItemInput("供试品", TubeRole.SAMPLE)],
        ),
    )
    page = open_templates(qapp, window, "experimenter")
    assert page.use_button.text() == "运行"
    assert not hasattr(page, "blank_run_button")
    select_row(qapp, page, "限度试验")
    selected = page.selected()
    assert selected is not None
    click(qapp, page.use_button)
    wizard = window.page("new")
    assert window.current_route == "new" and isinstance(wizard, NewExperimentPage)
    assert wizard.draft().template == selected.template
    assert wizard.reagent_back.text() == "返回模板管理"
    click(qapp, wizard.reagent_back)
    assert window.current_route == "templates"

    page.set_running_locked(True)
    assert not page.use_button.isEnabled()
    page.set_running_locked(False)
    assert page.use_button.isEnabled()


def test_user_template_can_be_copied_and_edited(
    qapp: QApplication, window: MainWindow, app_context: AppContext
) -> None:
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    created = app_context.templates.create_template(
        admin,
        TemplateDraft(
            "干扰试验",
            ExperimentType.INTERFERENCE,
            [TemplateItemInput(f"样品{i}", TubeRole.SAMPLE) for i in range(1, 5)],
        ),
    )
    page = open_templates(qapp, window, "admin")
    select_row(qapp, page, "干扰试验")
    assert page.new_button.isEnabled() and page.copy_button.isEnabled()
    assert page.edit_button.isEnabled()
    click(qapp, page.copy_button)
    assert names(page)[-1] == "干扰试验 副本"
    copy = page.selected()
    assert copy is not None and not copy.builtin and copy.template.tube_count == 4
    assert page.edit_button.isEnabled()
    assert any("复制模板 干扰试验 为 干扰试验 副本" in d for d in audit(app_context))
    assert app_context.database.templates.get(created.template_id) is not None


def test_editor_deletes_selected_tubes_instead_of_last_row(qapp: QApplication) -> None:
    draft = TemplateDraft(
        "测试",
        ExperimentType.LIMIT,
        [TemplateItemInput(f"样品{index}") for index in range(1, 4)],
    )
    dialog = TemplateEditorDialog(
        lambda _draft: BUILTIN_TEMPLATES[ExperimentType.INTERFERENCE], initial=draft
    )
    dialog.table.selectRow(0)
    dialog.table.selectRow(2)
    assert dialog.remove_button.isEnabled()
    dialog.remove_button.click()
    assert dialog.table.rowCount() == 2
    assert [dialog.table.cell_text(row, COL_SAMPLE) for row in range(2)] == ["样品1", "样品2"]


def test_create_a_template_with_the_editor(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_templates(qapp, window, "admin")

    def edit(dialog: TemplateEditorDialog) -> None:
        dialog.name.setText("我的灵敏度")
        dialog.type_box.setCurrentIndex(dialog.type_box.findData(ExperimentType.LIMIT.value))
        table = dialog.table
        table.cell_item(0, COL_SAMPLE).setText("样品甲")
        table.cell_item(0, COL_DILUTION).setText("10")
        table.cell_item(0, COL_SPIKE).setText("0.5")
        dialog.add_button.click()
        table.cell_item(1, COL_SAMPLE).setText("阴性对照")
        table.cell_item(1, COL_ROLE).setData(0x100, TubeRole.NEGATIVE_CONTROL.value)  # UserRole

    fake_dialog(monkeypatch, edit)
    click(qapp, page.new_button)
    assert names(page)[-1] == "我的灵敏度"
    info = page.selected()
    assert info is not None and info.template.name == "我的灵敏度" and not info.builtin
    template = info.template
    assert template.created_by == "admin" and template.created_at is not None
    assert template.created_at.utcoffset() is not None
    row = next(r for r in page.list_table.model.rows if r["name"] == "我的灵敏度")
    assert row["created_by"] == "admin" and row["created_at"] != "—"
    assert template.experiment_type is ExperimentType.LIMIT and template.tube_count == 2
    first, second = sorted(template.items, key=lambda i: i.tube_no)
    assert (first.sample_name, first.dilution_factor, first.spiked_endotoxin) == (
        "样品甲",
        10.0,
        0.5,
    )
    assert second.role is TubeRole.NEGATIVE_CONTROL
    assert any("新建模板 我的灵敏度" in d for d in audit(app_context))
    assert page.detail_table.row_count() == 2


def test_the_editor_reports_errors_without_closing(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    app_context.templates.create_template(
        admin,
        TemplateDraft("干扰试验", ExperimentType.INTERFERENCE, [TemplateItemInput("样品")]),
    )
    page = open_templates(qapp, window, "admin")
    shown: list[str] = []

    def run(self: TemplateEditorDialog) -> int:
        self.name.setText("  ")
        self.table.cell_item(0, COL_SAMPLE).setText("样品")
        self.save_button.click()
        shown.append(self.error_label.text())
        assert self.error_label.isVisibleTo(self) and self.result() != QDialog.DialogCode.Accepted
        self.name.setText("干扰试验")  # 与已有模板同名
        self.save_button.click()
        shown.append(self.error_label.text())
        self.table.cell_item(0, COL_SAMPLE).setText("  ")
        self.name.setText("不同名")
        self.save_button.click()
        shown.append(self.error_label.text())
        self.cancel_button.click()
        return int(self.result())

    monkeypatch.setattr(TemplateEditorDialog, "exec", run)
    click(qapp, page.new_button)
    assert shown == ["模板名称不能为空", "已有同名模板：干扰试验", "第 1 支试管的样品名称不能为空"]
    assert len(names(page)) == 1  # 一个都没有新增


def test_edit_a_custom_template(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    app_context.templates.create_template(
        admin,
        TemplateDraft(
            "限度试验",
            ExperimentType.LIMIT,
            [TemplateItemInput(f"供试品{i}", TubeRole.SAMPLE) for i in range(1, 9)],
        ),
    )
    page = open_templates(qapp, window, "admin")
    select_row(qapp, page, "限度试验")
    click(qapp, page.copy_button)
    seen: list[TemplateEditorDialog] = []

    def edit(dialog: TemplateEditorDialog) -> None:
        assert dialog.windowTitle() == "编辑模板"
        assert dialog.name.text() == "限度试验 副本" and dialog.table.rowCount() == 8
        dialog.name.setText("限度试验（改）")
        for _ in range(3):
            dialog.table.selectRow(dialog.table.rowCount() - 1)
            dialog.remove_button.click()
        dialog.table.cell_item(0, COL_SAMPLE).setText("供试品")

    fake_dialog(monkeypatch, edit, record=seen)
    click(qapp, page.edit_button)
    assert names(page)[-1] == "限度试验（改）"
    info = page.selected()
    assert info is not None and info.template.tube_count == 5
    assert info.template.items[0].sample_name == "供试品"
    assert any("编辑模板 限度试验（改）" in d for d in audit(app_context))
    # 删除到只剩一支后不能再删
    dialog = seen[0]
    assert dialog.table.rowCount() == 5


@pytest.mark.parametrize("username", ["experimenter", "analyst"])
def test_other_roles_can_only_view(
    qapp: QApplication,
    window: MainWindow,
    app_context: AppContext,
    monkeypatch: pytest.MonkeyPatch,
    username: str,
) -> None:
    admin = app_context.auth.login("admin", DEMO_PASSWORDS["admin"])
    app_context.templates.create_template(
        admin,
        TemplateDraft(
            "示例模板",
            ExperimentType.LIMIT,
            [TemplateItemInput(f"样品{i}", TubeRole.SAMPLE) for i in range(1, 5)],
        ),
    )
    page = open_templates(qapp, window, username)
    assert len(names(page)) == 1 and page.detail_table.row_count() == 4
    assert page.readonly_badge.isVisibleTo(page) and page.readonly_badge.text() == "只读"
    for button in (page.new_button, page.copy_button, page.edit_button):
        assert not button.isEnabled()
        assert button.toolTip() == "当前角色无此权限"
    assert "模板管理权限" in page.note.text()
    # 页面方法被直接调用（界面被绕过）：服务层拒绝，没有保存
    errors: list[str] = []

    def run(self: TemplateEditorDialog) -> int:
        self.name.setText("越权模板")
        self.table.cell_item(0, COL_SAMPLE).setText("样品")
        self.save_button.click()
        errors.append(self.error_label.text())
        self.cancel_button.click()
        return int(self.result())

    monkeypatch.setattr(TemplateEditorDialog, "exec", run)
    page.create_template()
    assert errors == ["当前角色无此权限"]
    page.copy_selected()
    assert len(names(page)) == 1
    window.logout()
    assert window.session is None


def test_admin_can_save_templates_after_previous_toast_expires(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent

    from gelinspect.ui.widgets.toast import Toast

    page = open_templates(qapp, window, "admin")
    for index in range(5):

        def edit(dialog: TemplateEditorDialog, index: int = index) -> None:
            dialog.name.setText(f"连续保存模板{index}")
            dialog.table.cell_item(0, COL_SAMPLE).setText("样品")

        fake_dialog(monkeypatch, edit)
        click(qapp, page.new_button)
        assert page.selected() is not None
        assert page.selected().template.name == f"连续保存模板{index}"  # type: ignore[union-attr]
        toast = getattr(window, "_gel_toast", None)
        assert isinstance(toast, Toast)
        toast.dismiss()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        settle(qapp)
    assert sum("新建模板 连续保存模板" in detail for detail in audit(app_context)) == 5


def test_create_template_dialog_save_and_run_starts_wizard(
    qapp: QApplication, window: MainWindow, app_context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = open_templates(qapp, window, "admin")

    def run_dialog(self: TemplateEditorDialog) -> int:
        assert self.run_button.isVisibleTo(self)
        assert self.run_button.text() == "运行"
        self.name.setText("新建即运行模板")
        self.table.cell_item(0, COL_SAMPLE).setText("供试品A")
        self.run_button.click()
        return int(self.result())

    monkeypatch.setattr(TemplateEditorDialog, "exec", run_dialog)
    click(qapp, page.new_button)
    assert window.current_route == "new"
    wizard = window.page("new")
    assert isinstance(wizard, NewExperimentPage)
    draft = wizard.draft()
    assert draft.template is not None
    assert draft.template.name == "新建即运行模板"
    assert any("新建模板 新建即运行模板" in detail for detail in audit(app_context))
