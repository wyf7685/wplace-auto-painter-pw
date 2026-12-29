import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QFileDialog

import app.config.model as config_module
import app.gui.config.editor.widget as editor_module
from app.config import GlobalConfig, UsersConfig
from app.gui.album.persistence import AlbumFiles, AlbumPreferences
from app.gui.configuration_coordinator import ConfigurationCoordinator
from app.gui.runtime import RunMode
from app.gui.shell import MainWindow, main_window
from app.gui.update import UpdateSnapshot, UpdateState
from app.gui.widgets import ConfirmDialog
from app.i18n import lang, tr
from app.wplace.album.feedback import FeedbackStats
from app.wplace.album.feedback.model import Event
from app.wplace.album.feedback.storage import FeedbackStore
from tests.config.gui.helpers import read_saved_preferences, wait_until


@pytest.fixture
def coordinator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ConfigurationCoordinator]:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    monkeypatch.setattr(main_window, "END", datetime.now(UTC) + timedelta(days=1))
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    monkeypatch.setattr(UsersConfig, "_cache", None)
    for module in (config_module, editor_module):
        monkeypatch.setattr(module, "USERS_CONFIG_FILE", tmp_path / "users.json")
        monkeypatch.setattr(module, "GLOBAL_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config_module, "USERS_SCHEMA_FILE", tmp_path / ".users.schema.json")
    monkeypatch.setattr(config_module, "GLOBAL_SCHEMA_FILE", tmp_path / ".config.schema.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    window = MainWindow(
        QIcon(),
        latest_log_sequence=lambda: 0,
        on_start=lambda: pytest.fail("Unexpected task start"),
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
    )
    configuration = ConfigurationCoordinator(window)
    try:
        wait_until(lambda: not configuration.is_busy)
        yield configuration
    finally:
        configuration.shutdown()
        window.config_editor.shutdown()
        window.allow_exit()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        lang.set_language(previous)


def test_consent_is_immediate_and_survives_interleaved_writes(
    coordinator: ConfigurationCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = coordinator.page
    feedback = coordinator.feedback
    assert page is not None
    assert feedback is not None
    card = page.feedback_card
    root = coordinator.files.path.parent / "feedback"
    assert not card.toggle.isChecked()
    assert not root.exists()
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: False)
    card.toggle.setChecked(True)
    assert not card.toggle.isChecked()
    assert not feedback.enabled
    assert not root.exists()
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)
    card.toggle.setChecked(True)
    coordinator.window.album_guide_dismissed.emit()
    coordinator.window.mode_changed.emit(RunMode.COMBINED)
    wait_until(lambda: not coordinator.is_busy)
    assert read_saved_preferences(coordinator.files, coordinator._executor) == AlbumPreferences(
        feedback_enabled=True, guide_dismissed=True, run_mode=RunMode.COMBINED
    )
    assert feedback.enabled
    assert card.toggle.isChecked()
    assert not page.is_dirty()
    assert not coordinator.files.path.exists()
    assert (root / "identity.json").is_file()


def test_failed_consent_write_never_enables_or_restores_recording(
    coordinator: ConfigurationCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = coordinator.page
    feedback = coordinator.feedback
    assert page is not None
    assert feedback is not None
    card = page.feedback_card
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)

    def reject(_preferences: AlbumPreferences) -> None:
        raise OSError("private-path")

    for enable in (True, False):
        with monkeypatch.context() as patch:
            patch.setattr(coordinator.files, "save_preferences", reject)
            card.toggle.setChecked(enable)
            wait_until(lambda: not coordinator.is_busy)
        assert not feedback.enabled
        assert not card.toggle.isChecked()
        assert card.warning.text() == tr("album.feedback.save_failed")
        mode = RunMode.COMBINED if enable else RunMode.ALBUM
        coordinator.window.mode_changed.emit(mode)
        saved = read_saved_preferences(coordinator.files, coordinator._executor)
        assert saved.run_mode is mode
        assert not saved.feedback_enabled
        if enable:
            assert not (coordinator.files.path.parent / "feedback").exists()
            card.toggle.setChecked(True)
            wait_until(lambda: not coordinator.is_busy)
            assert feedback.enabled


@pytest.mark.parametrize("fault", [OSError, ValueError, RuntimeError])
def test_failed_preparation_never_persists_consent(
    coordinator: ConfigurationCoordinator, monkeypatch: pytest.MonkeyPatch, fault: type[Exception]
) -> None:
    assert coordinator.page is not None
    assert coordinator.feedback is not None
    card = coordinator.page.feedback_card
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)
    with monkeypatch.context() as patch:
        patch.setattr(FeedbackStore, "initialize", Mock(side_effect=fault("storage unavailable")))
        patch.setattr(FeedbackStore, "stats", Mock(side_effect=RuntimeError("stats unavailable")))
        save = Mock(side_effect=OSError("read-only preferences"))
        patch.setattr(coordinator.files, "save_preferences", save)
        card.toggle.setChecked(True)
        wait_until(lambda: not coordinator.is_busy)
        save.assert_not_called()
    assert not coordinator.feedback.enabled
    assert not card.toggle.isChecked()
    assert card.toggle.isEnabled()
    assert not coordinator.files.load_preferences().feedback_enabled
    coordinator.window.mode_changed.emit(RunMode.COMBINED)
    saved = read_saved_preferences(coordinator.files, coordinator._executor)
    assert saved.run_mode is RunMode.COMBINED
    assert not saved.feedback_enabled


def test_failed_reenable_preserves_previous_records_without_activating(
    coordinator: ConfigurationCoordinator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert coordinator.page is not None
    feedback = coordinator.feedback
    assert feedback is not None
    card = coordinator.page.feedback_card
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)
    card.toggle.setChecked(True)
    wait_until(lambda: not coordinator.is_busy)
    event = Event(event="cycle_finished", run_id=UUID(int=1), cycle_id=UUID(int=2), seq=1, elapsed_ms=1)
    feedback.record(event, feedback.generation)
    card.toggle.setChecked(False)
    wait_until(lambda: not coordinator.is_busy)
    identity = coordinator.files.path.parent / "feedback" / "identity.json"
    previous = identity.read_bytes()
    observed: list[bool] = []

    def reject(_preferences: AlbumPreferences) -> None:
        observed.append(feedback.enabled)
        feedback.record(event, feedback.generation)
        raise OSError("read-only preferences")

    monkeypatch.setattr(coordinator.files, "save_preferences", reject)
    card.toggle.setChecked(True)
    wait_until(lambda: not coordinator.is_busy)
    assert observed == [False]
    assert not feedback.enabled
    assert not card.toggle.isChecked()
    assert not coordinator.files.load_preferences().feedback_enabled
    assert identity.read_bytes() == previous
    archive = tmp_path / "history.zip"
    feedback.export(archive)
    with ZipFile(archive) as package:
        assert Event.model_validate_json(package.read("events.jsonl")) == event


@pytest.fixture
def opted_in(tmp_path: Path) -> None:
    AlbumFiles(tmp_path).save_preferences(AlbumPreferences(feedback_enabled=True))


@pytest.mark.usefixtures("opted_in")
def test_export_after_opt_out_while_running_then_clear_when_idle(
    coordinator: ConfigurationCoordinator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = coordinator.page
    feedback = coordinator.feedback
    assert page is not None
    assert feedback is not None
    card = page.feedback_card
    assert card.toggle.isChecked()
    assert feedback.enabled
    event = Event(
        run_id=UUID(int=1),
        cycle_id=UUID(int=2),
        account_id=feedback.anonymize(123),
        seq=1,
        elapsed_ms=25,
        event="cycle_finished",
    )
    feedback.record(event, feedback.generation)
    wait_until(card.export_button.isEnabled)
    page.set_runtime_active(True)
    card.toggle.setChecked(False)
    wait_until(lambda: not coordinator.is_busy)
    assert not feedback.enabled
    assert not coordinator.files.load_preferences().feedback_enabled
    assert not card.clear_button.isEnabled()
    assert card.export_button.isEnabled()
    path = tmp_path / "feedback.zip"
    names: list[str] = []
    monkeypatch.setattr(QFileDialog, "selectFile", lambda _dialog, name: names.append(name))
    monkeypatch.setattr(QFileDialog, "exec", lambda _dialog: 1)
    monkeypatch.setattr(QFileDialog, "selectedFiles", lambda _dialog: [str(path)])
    card.export_button.click()
    assert len(names) == 1
    datetime.strptime(names[0], "album-feedback-%Y%m%d-%H%M%S.zip").astimezone()
    assert not card.export_button.isEnabled()
    assert not card.toggle.isEnabled()
    page.set_runtime_active(False)
    assert not card.clear_button.isEnabled()
    wait_until(lambda: not coordinator.is_busy)
    with ZipFile(path) as archive:
        assert Event.model_validate_json(archive.read("events.jsonl")) == event
    coordinator.window.set_update_state(UpdateSnapshot(UpdateState.APPLYING))
    assert not any(button.isEnabled() for button in (card.toggle, card.export_button, card.clear_button))
    coordinator.window.set_update_state(UpdateSnapshot(UpdateState.IDLE))
    identity = coordinator.files.path.parent / "feedback" / "identity.json"
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: False)
    card.clear_button.click()
    assert identity.exists()
    assert not coordinator.is_busy
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)
    card.clear_button.click()
    wait_until(lambda: not coordinator.is_busy)
    assert not identity.exists()
    assert not card.export_button.isEnabled()
    assert path.is_file()
    assert not page.is_dirty()


@pytest.fixture
def broken_identity(tmp_path: Path) -> None:
    files = AlbumFiles(tmp_path)
    files.save_preferences(AlbumPreferences(feedback_enabled=True))
    root = files.path.parent / "feedback"
    root.mkdir()
    (root / "identity.json").write_bytes(b"[" * 5000 + b"]" * 5000)


@pytest.fixture
def failed_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    AlbumFiles(tmp_path).save_preferences(AlbumPreferences(feedback_enabled=True))
    monkeypatch.setattr(FeedbackStore, "initialize", Mock(side_effect=RuntimeError("initialization failed")))
    monkeypatch.setattr(FeedbackStore, "stats", Mock(side_effect=RuntimeError("stats failed")))
    save = Mock(side_effect=OSError("read-only preferences"))
    original = AlbumFiles.save_preferences

    def persist(files: AlbumFiles, preferences: AlbumPreferences) -> None:
        save()
        original(files, preferences)

    monkeypatch.setattr(AlbumFiles, "save_preferences", persist)
    return save


def test_restore_and_rollback_failure_still_revokes_in_memory(
    failed_restore: Mock, coordinator: ConfigurationCoordinator
) -> None:
    assert coordinator.feedback is not None
    assert not coordinator.feedback.enabled
    assert coordinator.page is not None
    card = coordinator.page.feedback_card
    assert not card.toggle.isChecked()
    assert card.toggle.isEnabled()
    assert card.warning.text().splitlines() == [tr("album.feedback.save_failed"), tr("album.feedback.failed")]
    assert coordinator.files.load_preferences().feedback_enabled
    failed_restore.side_effect = None
    coordinator.window.mode_changed.emit(RunMode.COMBINED)
    saved = read_saved_preferences(coordinator.files, coordinator._executor)
    assert saved.run_mode is RunMode.COMBINED
    assert not saved.feedback_enabled


@pytest.mark.usefixtures("broken_identity")
def test_invalid_identity_does_not_block_album_load(coordinator: ConfigurationCoordinator) -> None:
    assert coordinator.page is not None
    card = coordinator.page.feedback_card
    assert coordinator.page.save_button.isEnabled()
    assert not card.toggle.isChecked()
    assert card.toggle.isEnabled()
    assert tr("album.feedback.failed") in card.warning.text()
    assert not coordinator.files.load_preferences().feedback_enabled


@pytest.mark.usefixtures("opted_in")
def test_recording_failure_preserves_export_and_releases_card(
    coordinator: ConfigurationCoordinator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feedback = coordinator.feedback
    assert feedback is not None
    assert coordinator.page is not None
    card = coordinator.page.feedback_card
    event = Event(event="cycle_finished", run_id=UUID(int=1), cycle_id=UUID(int=2), seq=1, elapsed_ms=1)
    feedback.record(event, feedback.generation)
    wait_until(card.export_button.isEnabled)
    summary = card.summary.text()
    monkeypatch.setattr(FeedbackStore, "append", Mock(side_effect=OSError("disk full")))
    for count in (1, 2):
        feedback.record(event, feedback.generation)
        wait_until(lambda n=count: tr("album.feedback.dropped", count=n) in card.warning.text())
        assert card.summary.text() == summary
        assert card.export_button.isEnabled()
    path = tmp_path / "existing.zip"
    monkeypatch.setattr(QFileDialog, "exec", lambda _dialog: 1)
    monkeypatch.setattr(QFileDialog, "selectedFiles", lambda _dialog: [str(path)])
    with monkeypatch.context() as patch:
        patch.setattr(feedback, "export", Mock(side_effect=RuntimeError("export fault")))
        card.export_button.click()
        wait_until(lambda: not coordinator.is_busy)
        assert card.export_button.isEnabled()
        assert tr("album.feedback.failed") in card.warning.text()
    card.export_button.click()
    wait_until(lambda: not coordinator.is_busy)
    with ZipFile(path) as package:
        assert Event.model_validate_json(package.read("events.jsonl")) == event


def test_feedback_summary_and_errors_retranslate_without_reset(coordinator: ConfigurationCoordinator) -> None:
    page = coordinator.page
    assert page is not None
    card = page.feedback_card
    card.set_stats(FeedbackStats(accounts=2, cycles=8, events=300, size=2048, dropped=4, failed=True))
    for language in ("en_US", "zh_CN", "lzh"):
        lang.set_language(language)
        page.retranslate()
        assert card.summary.text() == tr("album.feedback.summary", accounts=2, cycles=8, events=300, size="2.0 KiB")
        assert tr("album.feedback.failed") in card.warning.text()
        assert tr("album.feedback.dropped", count=4) in card.warning.text()
        assert not page.is_dirty()
