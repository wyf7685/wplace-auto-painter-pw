import json
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QFileDialog
from qfluentwidgets import InfoBar

from app import const
from app.config import load_shared_template
from app.config.shared_template import SharedTemplate
from app.gui.capture import CaptureDialog
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import SourceAdapter
from app.gui.config.template import ShareDialog, preview, share_dialog
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
from tests.config.gui.helpers import (
    fill_valid_user,
    make_shared_template,
    make_test_image,
    reload_users,
    save_users,
    wait_preview_image,
    wait_until,
)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "#aaaaaa"),
        ({"hasPlaced": True}, "#aaaaaa"),
        ({"colorPaletteMode": "all"}, "#aaaaaa"),
        ({"colorPaletteMode": "free"}, "#d2d2d2"),
        ({"colorPaletteMode": "template", "templateColorIdxs": [0, 1, 1, 64]}, "#000000"),
        ({"colorPaletteMode": "template", "templateColorIdxs": [0, -1, 64]}, "#aaaaaa"),
        ({"colorPaletteMode": "template"}, "#aaaaaa"),
        ({"colorPaletteMode": "unlocked", "templateColorIdxs": [1]}, "#aaaaaa"),
    ],
)
def test_share_palette(tmp_path: Path, options: dict[str, object], expected: str) -> None:
    result = load_shared_template(make_shared_template(tmp_path, **options))
    assert result.coords.as_tuple() == (1023, 1023, 989, 994)
    assert result.unlocked == (options.get("colorPaletteMode") == "unlocked")
    image = QImage.fromData(result.png)
    assert (image.width(), image.height()) == (28, 17)
    assert image.pixelColor(27, 16).name() == expected


def _capture_file(
    editor: ConfigEditorWidget,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before_delivery: Callable[[], None] | None = None,
) -> tuple[str, str]:
    source = editor.user_detail_card.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    execute = CaptureDialog.exec
    accepted: list[tuple[str, str]] = []
    timed_out: list[bool] = []

    def exec_capture(dialog: CaptureDialog) -> int:
        poll = QTimer(dialog)
        timeout = QTimer(dialog)
        timeout.setSingleShot(True)

        def load() -> None:
            dialog.source.setCurrentItem("file")
            dialog.browse.click()
            poll.start(10)

        def use_template() -> None:
            if dialog.frame is not None:
                poll.stop()
                dialog.panel.select_all.click()
                dialog.yesButton.click()

        def abort() -> None:
            timed_out.append(True)
            dialog.reject()

        poll.timeout.connect(use_template)
        timeout.timeout.connect(abort)
        timeout.start(5000)
        QTimer.singleShot(0, dialog, load)
        result = execute(dialog)
        poll.stop()
        timeout.stop()
        if result == int(dialog.DialogCode.Accepted) and editor.is_busy:
            accepted.append((dialog.name, dialog.display_name))
            if before_delivery:
                before_delivery()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
        patch.setattr(CaptureDialog, "exec", exec_capture)
        source.capture_button.click()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not timed_out, "Timed out importing the selected capture"
    (result,) = accepted
    return result


def test_capture_replaces_staged_share_without_overwriting_saved_template(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "1,2,3,4")
    assert save_users(editor).success
    saved = editor.session.users[0].fields.copy()
    stored = const.TEMPLATES_DIR / f"{saved[('template', 'file_id')]}.png"
    original = stored.read_bytes()
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    form._import_template(make_shared_template(tmp_path, name="other"))
    previous = Path(str(form.value(("_template_source",))))
    path = make_shared_template(tmp_path, colorPaletteMode="unlocked")
    alias, display = _capture_file(editor, path, monkeypatch)
    staged = Path(str(form.value(("_template_source",))))
    wait_until(lambda: not previous.exists())
    assert staged.is_file()
    assert staged.name not in display
    assert display
    assert source.line_edit.text() == display
    assert alias
    assert form.value(("template", "alias")) == alias
    assert form.value(("template", "coords")) == "(Tl X: 1023, Tl Y: 1023, Px X: 989, Px Y: 994)"
    assert not form.value(("selected_area",))
    assert any(bar.content == tr("config.share.unlocked") for bar in editor.window().findChildren(InfoBar))
    assert wait_preview_image(form.preview).pixelColor(0, 0).name() == "#aaaaaa"
    assert stored.read_bytes() == original
    form.set_value(("template", "alias"), "Hand edited")
    source.clear_button.click()
    wait_until(lambda: not staged.exists())
    assert editor.session.users[0].fields == {**saved, ("template", "alias"): "Hand edited"}

    _capture_file(editor, path, monkeypatch)
    staged = Path(str(form.value(("_template_source",))))
    assert save_users(editor).success
    wait_until(lambda: not staged.exists())
    assert not source.original_paths
    saved_template = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))["users"][0]["template"]
    assert saved_template["coords"] == {"tlx": 1023, "tly": 1023, "pxx": 989, "pxy": 994}
    image = QImage(str(const.TEMPLATES_DIR / f"{saved_template['file_id']}.png"))
    assert image.pixelColor(27, 16).name() == "#aaaaaa"


@pytest.mark.parametrize("shutdown", [False, True])
def test_late_capture_is_discarded_after_rebinding_or_shutdown(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shutdown: bool,
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    first = editor.session.users[0]
    second = editor.session.add_user()
    editor.select_user(first.key)
    before = [user.fields.copy() for user in editor.session.users]
    interrupt = editor.shutdown if shutdown else lambda: editor.select_user(second.key)
    _capture_file(editor, make_shared_template(tmp_path), monkeypatch, interrupt)
    assert [user.fields for user in editor.session.users] == before
    staging = editor.user_detail_card._staging
    assert staging is not None
    assert not any(Path(staging.name).iterdir())


def test_unlocked_share_preview_and_save(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "0,0,5,5")
    path = make_shared_template(tmp_path, colorPaletteMode="unlocked")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    source.action_button.click()
    app.processEvents()
    assert source.line_edit.text() == str(path)
    assert not form.value(("selected_area",))
    assert any(
        bar.isVisible() and bar.content == tr("config.share.unlocked") for bar in editor.window().findChildren(InfoBar)
    )
    assert wait_preview_image(form.preview).pixelColor(0, 0).name() == "#aaaaaa"
    staged = Path(str(form.value(("_template_source",))))
    assert staged.is_file()
    path.unlink()
    assert save_users(editor).success
    wait_until(lambda: not staged.exists())
    assert not source.original_paths
    saved = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))["users"][0]
    assert saved.get("selected_area") is None
    template = saved["template"]
    assert template["alias"] == "overlay.png"
    assert template["coords"] == {"tlx": 1023, "tly": 1023, "pxx": 989, "pxy": 994}
    stored = QImage(str(const.TEMPLATES_DIR / f"{template['file_id']}.png"))
    assert stored.pixelColor(27, 16).name() == "#aaaaaa"


def test_invalid_share_preserves_draft(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    before = editor.session.users[0].fields.copy()
    path = make_shared_template(tmp_path, canvas={"type": "headquarters"})
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    source = editor.user_detail_card.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    source.action_button.click()
    assert editor.session.users[0].fields == before
    assert any(bar.content == tr("config.share.invalid") for bar in editor.window().findChildren(InfoBar))


def test_unplaced_share_preserves_draft(config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    before = editor.session.users[0].fields.copy()
    editor.user_detail_card._import_template(make_shared_template(tmp_path, hasPlaced=False))
    assert editor.session.users[0].fields == before
    assert any(bar.content == tr("config.share.unplaced") for bar in editor.window().findChildren(InfoBar))


def test_share_result_is_discarded_after_rebinding(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    first = editor.session.users[0]
    second = editor.session.add_user()
    editor.select_user(first.key)
    before = [user.fields.copy() for user in editor.session.users]
    path = make_shared_template(tmp_path)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    source = editor.user_detail_card.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    execute = ShareDialog.exec

    def exec_with_rebind(dialog: ShareDialog) -> int:
        QTimer.singleShot(0, lambda: editor.select_user(second.key))
        return execute(dialog)

    monkeypatch.setattr(ShareDialog, "exec", exec_with_rebind)
    source.action_button.click()
    assert editor.session.selected_key == second.key
    assert [user.fields for user in editor.session.users] == before
    assert not source.original_paths
    assert not editor.is_busy


def test_clear_restores_saved_template_and_unsaved_edits(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "1,2,3,4")
    assert save_users(editor).success
    before = editor.session.users[0].fields.copy()
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    form._import_template(make_shared_template(tmp_path))
    source.clear_button.click()
    assert editor.session.users[0].fields == before
    assert not editor.has_unsaved_changes()
    assert wait_preview_image(form.preview).pixelColor(0, 0).name() == "#ff0000"

    form.set_value(("template", "alias"), "Pending alias")
    form.set_value(("template", "coords"), "2,3,4,5")
    form.set_value(("selected_area",), "2,3,4,5")
    draft = editor.session.users[0].fields.copy()
    form._import_template(make_shared_template(tmp_path, name="first"))
    form._import_template(make_shared_template(tmp_path, name="second"))
    form._import_template(make_shared_template(tmp_path, schemaVersion="invalid"))
    assert form.value(("template", "alias")) == "second"
    source.clear_button.click()
    assert editor.session.users[0].fields == draft
    assert save_users(editor).success
    saved = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))["users"][0]
    assert saved["template"]["file_id"] == before[("template", "file_id")]
    assert saved["template"]["coords"] == {"tlx": 2, "tly": 3, "pxx": 4, "pxy": 5}
    assert saved["selected_area"] == [2, 3, 4, 5]


def test_share_undo_is_per_account_and_preserves_manual_fields(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    fill_valid_user(editor, tmp_path)
    first = editor.session.users[0]
    form._import_template(make_shared_template(tmp_path))
    form.set_value(("template", "coords"), "8,7,6,5")
    second = editor.session.add_user()
    editor.select_user(second.key)
    form.set_value(("template", "coords"), "4,3,2,1")
    form._import_template(make_shared_template(tmp_path))
    form.set_value(("template", "alias"), "Manual")
    form.set_value(("selected_area",), "1,1,2,2")
    editor.select_user(first.key)
    replacement = tmp_path / "replacement.png"
    make_test_image(replacement)
    form.set_value(("_template_source",), str(replacement))
    assert form.value(("template", "coords")) == "8,7,6,5"
    assert form.value(("template", "alias")) == "source"
    editor.select_user(second.key)
    form.set_value(("_template_source",), "")
    assert form.value(("template", "coords")) == "4,3,2,1"
    assert form.value(("template", "alias")) == "Manual"
    assert form.value(("selected_area",)) == "1,1,2,2"


def test_saved_share_becomes_next_undo_baseline(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form._import_template(make_shared_template(tmp_path, name="saved"))
    assert save_users(editor).success
    form._import_template(make_shared_template(tmp_path, name="replacement"))
    form.set_value(("_template_source",), "")
    assert form.value(("template", "alias")) == "saved"
    assert not editor.has_unsaved_changes()
    form.set_value(("template", "alias"), "discarded")
    form._import_template(make_shared_template(tmp_path))
    staged = Path(str(form.value(("_template_source",))))
    assert staged.is_file()
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    reload_users(editor)
    wait_until(lambda: not staged.exists())
    editor.select_user(editor.session.users[0].key)
    form._import_template(make_shared_template(tmp_path))
    form.set_value(("_template_source",), "")
    assert form.value(("template", "alias")) == "saved"


def test_staged_images_follow_live_accounts(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    original = fill_valid_user(editor, tmp_path)
    first = editor.session.users[0]
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    share = make_shared_template(tmp_path)
    form._import_template(share)
    old = Path(str(form.value(("_template_source",))))
    assert old.is_file()
    form._import_template(share)
    current = Path(str(form.value(("_template_source",))))
    wait_until(lambda: not old.exists())
    assert set(source.original_paths) == {str(current)}
    editor._sidebar.add_user_btn.click()
    form._import_template(share)
    other = Path(str(form.value(("_template_source",))))
    assert other.is_file()
    form.set_value(("_template_source",), str(original))
    wait_until(lambda: not other.exists())
    assert current.is_file()
    assert set(source.original_paths) == {str(current)}
    editor.select_user(first.key)
    assert source.line_edit.text() == str(share)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor._sidebar.remove_user_btn.click()
    wait_until(lambda: not current.exists())
    assert not source.original_paths
    assert original.is_file()
    assert share.is_file()


def test_clear_waits_for_active_preview(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    form._import_template(make_shared_template(tmp_path))
    staged = Path(str(form.value(("_template_source",))))
    started, resume = Event(), Event()
    read_image = preview.read_image

    def pause_read(path: Path) -> bytes:
        if path == staged:
            started.set()
            assert resume.wait(5)
        return read_image(path)

    monkeypatch.setattr(preview, "read_image", pause_read)
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    try:
        wait_until(started.is_set)
        source.clear_button.click()
        assert staged.is_file()
    finally:
        resume.set()
    wait_until(lambda: not staged.exists())
    assert not source.original_paths


@pytest.mark.parametrize("phase", ["queued", "converting", "writing", "delivering"])
def test_cancelled_share_leaves_no_staged_image(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    app, editor = config_editor
    source = make_shared_template(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    started, resume = Event(), Event()
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    monkeypatch.setattr(QThreadPool, "globalInstance", lambda: pool)
    converted, writes = [], []
    original_open = Path.open

    def pause() -> None:
        started.set()
        assert resume.wait(5)

    def load(path: Path) -> SharedTemplate:
        converted.append(path)
        if phase == "converting":
            pause()
        return load_shared_template(path)

    def open_file(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, mode, *args, **kwargs)
        if path.parent == staging and mode == "xb":
            writes.append(path)
            if phase == "writing":
                pause()
        return stream

    monkeypatch.setattr(share_dialog, "load_shared_template", load)
    monkeypatch.setattr(Path, "open", open_file)
    if phase == "queued":
        pool.start(pause)
    dialog = ShareDialog(editor, source, staging)
    dialog.show()
    try:
        if phase == "delivering":
            # Wait without pumping Qt so the worker result is still queued.
            assert pool.waitForDone(5000)
            assert len(list(staging.iterdir())) == 1
        else:
            assert started.wait(5)
        dialog.cancelButton.click()
    finally:
        resume.set()
    assert pool.waitForDone(5000)
    wait_until(lambda: not dialog.isVisible())
    app.processEvents()
    assert dialog.result() == dialog.DialogCode.Rejected
    assert dialog.take_source() is None
    assert not list(staging.iterdir())
    assert bool(converted) == (phase != "queued")
    assert bool(writes) == (phase in {"writing", "delivering"})
    dialog.deleteLater()
