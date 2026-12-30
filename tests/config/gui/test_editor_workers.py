import json
import threading
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from qfluentwidgets import InfoBar

import app.gui.config.editor.workers as editor_workers_module
from app.config import UsersConfig
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import PurchaseAdapter
from app.gui.config.persistence import SaveRequest, SaveResult
from app.gui.config.sections import Section
from app.gui.config.session import SaveSnapshot
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
from app.schemas import PurchaseMaxChargeConfig
from tests.config.gui.helpers import fill_valid_user, make_test_image, reload_users, save_users, wait_until


def test_initial_validation_and_scoped_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, source = config_editor
    fill_valid_user(source, tmp_path)
    assert save_users(source).success
    source.global_file.write_text('{"proxy":"https://localhost:10809"}', encoding="utf-8")
    document = json.loads(source.users_file.read_bytes())
    document["users"][0]["min_paint_charges"] = 0
    source.users_file.write_text(json.dumps(document), encoding="utf-8")
    editor = ConfigEditorWidget(
        global_file=source.global_file, users_file=source.users_file, templates_dir=source.templates_dir
    )
    try:
        editor.finish_pending_operations()
        editor.show()
        app.processEvents()
        assert not editor.has_unsaved_changes()
        assert {(issue.user_key, issue.path) for issue in editor.issues} == {
            (None, ("proxy",)),
            ("user-1", ("min_paint_charges",)),
        }
        item = editor.users_list.item(0)
        assert item.data(Qt.ItemDataRole.UserRole) == 1
        assert editor.global_button.toolTip() == tr("config.errors.count", count=1)
        assert item.toolTip() == tr("config.errors.count", count=1)
        assert editor.user_detail_card._errors[("min_paint_charges",)].isVisible()
        editor.global_file.write_text("{}", encoding="utf-8")
        editor.reload_from_disk(Section.GLOBAL)
        editor.finish_pending_operations()
        assert [issue.path for issue in editor.issues] == [("min_paint_charges",)]
        assert editor.error_button.text() == tr("config.errors.locate")
        document["users"][0]["min_paint_charges"] = 30
        editor.users_file.write_text(json.dumps(document), encoding="utf-8")
        reload_users(editor)
        assert not editor.error_summary.isVisible()
        assert not editor.has_unsaved_changes()
    finally:
        editor.finish_pending_operations()
        editor.user_detail_card.preview.set_source(None, None)
        editor.close()
        editor.deleteLater()
        app.processEvents()


def test_only_initial_load_prunes_templates(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    orphan = editor.templates_dir / f"{uuid4()}.png"
    make_test_image(orphan)
    reload_users(editor)
    assert orphan.exists()
    restarted = ConfigEditorWidget(
        global_file=editor.global_file, users_file=editor.users_file, templates_dir=editor.templates_dir
    )
    try:
        wait_until(lambda: not restarted.is_busy)
        assert not orphan.exists()
    finally:
        restarted.finish_pending_operations()
        restarted.user_detail_card.preview.set_source(None, None)
        restarted.close()
        restarted.deleteLater()


@pytest.mark.parametrize("target", [None, 0, 450])
def test_unchanged_purchase_target_survives_save_and_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], target: int | None
) -> None:
    _, editor = config_editor
    editor.templates_dir.mkdir()
    make_test_image(editor.templates_dir / "template.png")
    raw = {
        "browser": "chromium",
        "users": [
            {
                "identifier": "purchase-user",
                "credentials": {"token": "redacted-test-token"},
                "template": {"file_id": "template", "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}},
                "auto_purchase": {"type": "max_charges", "target_max": target, "retain_droplets": 0},
            },
        ],
    }
    editor.users_file.write_text(json.dumps(raw), encoding="utf-8")
    reload_users(editor)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    expected_text = "" if target is None else str(target)
    assert purchase.target.text() == expected_text
    assert not editor.has_unsaved_changes()

    assert save_users(editor).success

    saved = UsersConfig.model_validate_json(editor.users_file.read_text(encoding="utf-8"))
    assert isinstance(saved.users[0].auto_purchase, PurchaseMaxChargeConfig)
    assert saved.users[0].auto_purchase.target_max == target
    assert not editor.has_unsaved_changes()
    reload_users(editor)
    assert purchase.target.text() == expected_text
    assert not editor.has_unsaved_changes()


@pytest.mark.parametrize(("show_message", "with_callback"), [(False, True), (True, False)])
def test_corrupt_config_is_read_only_until_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], show_message: bool, with_callback: bool
) -> None:
    app, editor = config_editor
    editor.users_file.write_text("{", encoding="utf-8")
    reload_users(editor)
    assert editor.global_form.isEnabled()
    assert not editor.user_detail_card.isEnabled()
    finished: list[SaveResult] = []
    callbacks: list[SaveResult] = []
    editor.save_finished.connect(finished.append)
    editor.request_save(callbacks.append if with_callback else None, show_message=show_message, scope=Section.USERS)
    app.processEvents()
    assert len(finished) == 1
    assert not finished[0].success
    assert finished[0].error == tr("config.load.read_failed", path=editor.users_file)
    assert callbacks == (finished if with_callback else [])
    assert not editor.is_busy
    bars = editor.findChildren(InfoBar)
    assert bool(bars) is show_message
    if show_message:
        assert bars[-1].duration < 0
    assert editor.users_file.read_text(encoding="utf-8") == "{"
    editor.users_file.unlink()
    reload_users(editor)
    assert editor.editing_host.isEnabled()


@pytest.fixture
def held_save_events(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    entered, release = threading.Event(), threading.Event()
    real_save = editor_workers_module.save_session

    def held_save(
        session: SaveSnapshot,
        *,
        global_file: Path,
        users_file: Path,
        templates_dir: Path,
        request: SaveRequest,
    ) -> SaveResult:
        entered.set()
        assert release.wait(5)
        return real_save(
            session, global_file=global_file, users_file=users_file, templates_dir=templates_dir, request=request
        )

    monkeypatch.setattr(editor_workers_module, "save_session", held_save)
    return entered, release


@pytest.mark.parametrize(("show_message", "with_callback"), [(False, True), (True, False)])
def test_save_keeps_event_loop_responsive_and_rejects_duplicate_request(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    held_save_events: tuple[threading.Event, threading.Event],
    tmp_path: Path,
    show_message: bool,
    with_callback: bool,
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    entered, release = held_save_events
    results: list[SaveResult] = []
    ticks: list[bool] = []
    finished: list[SaveResult] = []
    editor.save_finished.connect(finished.append)
    try:
        editor.request_save(results.append, show_message=False)
        assert entered.wait(5)
        QTimer.singleShot(0, lambda: ticks.append(True))
        QTest.qWait(10)
        assert ticks == [True]
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        duplicate: list[SaveResult] = []
        editor.request_save(duplicate.append if with_callback else None, show_message=show_message)
        assert len(finished) == 1
        assert not finished[0].success
        assert finished[0].error == tr("config.save.busy")
        assert duplicate == (finished if with_callback else [])
        assert editor.is_busy
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        assert bool(editor.findChildren(InfoBar)) is show_message
        assert not results
    finally:
        release.set()
        editor.finish_pending_operations()
    assert len(results) == 1
    assert results[0].success
    assert len(finished) == 2
    assert finished[1] == results[0]
    assert editor.editing_host.isEnabled()


def test_queued_load_completion_does_not_drain_next_save(
    config_editor: tuple[QApplication, ConfigEditorWidget], held_save_events: tuple[threading.Event, threading.Event]
) -> None:
    app, editor = config_editor
    entered, release = held_save_events
    editor.reload_from_disk(Section.GLOBAL)
    editor.finish_pending_operations()
    editor.global_form.set_value(("check_update",), False)
    results: list[SaveResult] = []
    try:
        editor.request_save(results.append, scope=Section.GLOBAL, show_message=False)
        assert entered.wait(5)
        app.processEvents()
        assert editor.is_busy
        assert not editor.editing_host.isEnabled()
        assert not results
    finally:
        release.set()
        editor.finish_pending_operations()
    app.processEvents()
    assert [result.success for result in results] == [True]
    assert not editor.session.has_global_changes()


def test_migration_keeps_editor_responsive(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    source = fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    document = json.loads(editor.users_file.read_text("utf-8"))
    template = document["users"][0]["template"]
    original_id = template["file_id"]
    legacy = editor.templates_dir / "old.png"
    (editor.templates_dir / f"{original_id}.png").rename(legacy)
    template["file_id"] = "old"
    editor.users_file.write_text(json.dumps(document), encoding="utf-8")
    entered, release = threading.Event(), threading.Event()
    read = Path.read_bytes

    def held_read(path: Path) -> bytes:
        if path == legacy:
            entered.set()
            assert release.wait(5)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", held_read)
    try:
        editor.reload_users_button.click()
        assert entered.wait(5)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        wait_until(lambda: bool(ticks))
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        results: list[SaveResult] = []
        editor.request_save(results.append, show_message=False)
        assert results[0].error == tr("config.save.busy")
    finally:
        release.set()
    wait_until(lambda: not editor.is_busy)
    assert editor.editing_host.isEnabled()
    file_id = editor.session.users[0].fields[("template", "file_id")]
    assert isinstance(file_id, str)
    assert UUID(file_id).version == 4
    assert file_id != original_id
    assert (editor.templates_dir / f"{file_id}.png").read_bytes() == source.read_bytes()


def test_save_settings_with_incomplete_user(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    editor.user_detail_card.set_value(("identifier",), "unfinished")
    editor.select_globals()
    editor.global_form.set_value(("check_update",), False)
    editor.save_global_button.click()
    wait_until(lambda: not editor.is_busy)
    assert not json.loads(editor.global_file.read_bytes())["check_update"]
    assert not editor.users_file.exists()
    assert editor.session.has_users_changes()
    assert not editor.session.has_global_changes()
    editor.session.remove_user("user-1")
    editor.save_users_button.click()
    wait_until(lambda: not editor.is_busy)
    assert json.loads(editor.users_file.read_bytes())["users"] == []
    results: list[SaveResult] = []
    editor.request_save(results.append, scope="start", show_message=False)
    wait_until(lambda: bool(results))
    assert results[0].error == tr("config.save.no_users")
    assert not editor.global_button.toolTip()
    assert editor.global_button._count == 0


def test_raw_section_cannot_select_other_drafts(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    editor.global_form.set_value(("check_update",), False)
    editor.session.add_user()
    before = editor.session.snapshot()
    for name in ("global", "users"):
        raw = cast("Section", name)
        with pytest.raises(TypeError, match="Section"):
            editor.request_save(scope=raw, show_message=False)
        with pytest.raises(TypeError, match="Section"):
            editor.reload_from_disk(raw)
        assert not editor.is_busy
        assert editor.session.snapshot() == before


@pytest.mark.parametrize("global_section", [True, False])
def test_reload_discards_only_confirmed_section(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, global_section: bool
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    editor.global_form.set_value(("check_update",), False)
    editor.user_detail_card.set_value(("identifier",), "draft")
    button = editor.reload_global_button if global_section else editor.reload_users_button
    assert button.isVisible()
    assert button.isEnabled()
    for accept in (False, True):

        def respond(choice: bool = accept) -> None:
            dialog = QApplication.activeModalWidget()
            assert isinstance(dialog, ConfirmDialog)
            (dialog.yes_button if choice else dialog.no_button).click()

        QTimer.singleShot(0, respond)
        button.click()
        wait_until(lambda: not editor.is_busy)
        if not accept:
            assert editor.session.has_users_changes()
            assert editor.session.has_global_changes()
    assert editor.global_form.value(("check_update",)) is global_section
    assert editor.user_detail_card.value(("identifier",)) == ("draft" if global_section else "user-1")
    assert editor.session.has_users_changes() is global_section
    assert editor.session.has_global_changes() is not global_section
