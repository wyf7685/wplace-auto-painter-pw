from PySide6.QtWidgets import QWidget
lazy from PySide6.QtWidgets import QHBoxLayout
lazy from qfluentwidgets import CaptionLabel

lazy from ..theme import colors, set_label_color
lazy from .model import DownloadProgress


def _format_bytes(value: float) -> str:
    if value < 1024:
        return f"{value:.0f} B"
    if value < 1024**2:
        return f"{value / 1024:.1f} KiB"
    if value < 1024**3:
        return f"{value / 1024**2:.2f} MiB"
    return f"{value / 1024**3:.2f} GiB"


class DownloadDetails(QWidget):
    def __init__(self, parent: QWidget, *, font_size: int = 12) -> None:
        super().__init__(parent)
        self.verifying = False
        self.setStyleSheet(f"QLabel {{ font-size: {font_size}px; }}")
        self.size_label = CaptionLabel("", self)
        self.speed_label = CaptionLabel("", self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        set_label_color(self.size_label, colors.TEXT_MUTED)
        set_label_color(self.speed_label, colors.TEXT_MUTED)
        layout.addWidget(self.size_label)
        layout.addStretch(1)
        layout.addWidget(self.speed_label)
        self.hide()

    def set_progress(self, progress: DownloadProgress | None) -> None:
        self.verifying = progress is not None and progress.verifying
        if progress is None:
            self.hide()
            return
        self.size_label.setText(f"{_format_bytes(progress.downloaded)} / {_format_bytes(progress.total)}")
        speed = progress.bytes_per_second
        self.speed_label.setVisible(not self.verifying)
        self.speed_label.setText("--" if speed is None else f"{_format_bytes(speed)}/s")
        self.show()
