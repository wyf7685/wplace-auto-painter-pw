lazy from collections.abc import Callable

lazy from PySide6.QtWidgets import QApplication, QWidget

lazy from ..update import UpdateSnapshot
lazy from .dialog import ReleaseNotesDialog


class ReleaseNotesHost:
    def __init__(
        self,
        parent: QWidget,
        on_update: Callable[[], None],
        on_dismissal: Callable[[str, bool], None],
        on_closed: Callable[[], None],
    ) -> None:
        self._parent = parent
        self._on_update = on_update
        self._on_dismissal = on_dismissal
        self._on_closed = on_closed
        self._current: ReleaseNotesDialog | None = None

    @property
    def current(self) -> ReleaseNotesDialog | None:
        return self._current

    @property
    def blocks_notifications(self) -> bool:
        return self._current is not None

    @property
    def installed_visible(self) -> bool:
        # MessageBoxBase is an embedded child widget; hiding MainWindow to tray makes isVisible() False
        # even while the dialog remains mounted and awaiting background fetch results.
        dialog = self._current
        return bool(dialog is not None and not dialog.is_closing and dialog.is_installed_mode)

    def set_dismissed_version(self, version: str | None) -> None:
        if self._current is not None:
            self._current.set_dismissed_version(version)

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        if self._current is not None:
            self._current.set_update_state(snapshot)

    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._current is not None:
            self._current.set_update_progress(downloaded, total)

    def show(
        self,
        snapshot: UpdateSnapshot,
        *,
        installed: bool,
        dismissed_version: str | None,
        progress: tuple[int, int] | None,
    ) -> ReleaseNotesDialog:
        callback = None if installed else self._on_update
        dialog = self._current
        if dialog is not None and not dialog.is_closing:
            dialog.set_content(
                state=snapshot.state,
                version=snapshot.version,
                release_notes=snapshot.release_notes,
                latest_version=snapshot.latest_version,
                release_url=snapshot.release_url,
                installed_mode=installed,
                on_update=callback,
            )
            dialog.set_dismissed_version(dismissed_version)
            if not installed and snapshot.state == "downloading" and progress is not None:
                dialog.set_update_progress(*progress)
            if self._parent.isVisible():
                dialog.raise_()
                dialog.activateWindow()
            return dialog

        dialog = ReleaseNotesDialog(
            self._parent,
            version=snapshot.version,
            release_notes=snapshot.release_notes,
            state=snapshot.state,
            latest_version=snapshot.latest_version,
            release_url=snapshot.release_url,
            installed_mode=installed,
            on_update=callback,
        )
        dialog.set_dismissed_version(dismissed_version)
        if not installed and snapshot.state == "downloading" and progress is not None:
            dialog.set_update_progress(*progress)
        dialog.dismissal_changed.connect(self._on_dismissal)
        self._current = dialog

        def cleanup(_result: int) -> None:
            if self._current is dialog:
                self._current = None
                if (
                    self._parent.isVisible()
                    and not self._parent.isMinimized()
                    and QApplication.activeModalWidget() is None
                ):
                    self._on_closed()
            dialog.deleteLater()

        dialog.finished.connect(cleanup)
        dialog.open()
        return dialog
