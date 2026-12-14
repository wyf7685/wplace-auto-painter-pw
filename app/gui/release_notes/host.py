lazy from collections.abc import Callable

lazy from PySide6.QtWidgets import QWidget

lazy from ..update.model import UpdateSnapshot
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
        self.current: ReleaseNotesDialog | None = None

    @property
    def installed_visible(self) -> bool:
        dialog = self.current
        return bool(dialog is not None and not dialog.is_closing and dialog.isVisible() and dialog.is_installed_mode)

    def show(
        self,
        snapshot: UpdateSnapshot,
        *,
        installed: bool,
        dismissed_version: str | None,
        progress: tuple[int, int] | None,
    ) -> ReleaseNotesDialog:
        callback = None if installed else self._on_update
        dialog = self.current
        if dialog is not None and not dialog.is_closing and dialog.isVisible():
            dialog.set_content(
                state=snapshot.state,
                version=snapshot.version,
                release_notes=snapshot.release_notes,
                latest_version=snapshot.latest_version,
                release_url=snapshot.release_url,
                installed_mode=installed,
                on_update=callback,
            )
            if not installed and snapshot.state == "downloading" and progress is not None:
                dialog.set_update_progress(*progress)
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
        if not installed and snapshot.state == "downloading" and progress is not None:
            dialog.set_update_progress(*progress)
        dialog.set_dismissed_version(dismissed_version)
        dialog.dismissal_changed.connect(self._on_dismissal)
        self.current = dialog

        def cleanup(_result: int) -> None:
            # A closing dialog can finish after its replacement has opened.
            if self.current is dialog:
                self.current = None
                self._on_closed()
            dialog.deleteLater()

        dialog.finished.connect(cleanup)
        dialog.open()
        return dialog
