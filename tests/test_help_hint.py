import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from qfluentwidgets import ToolTipFilter

from app.gui.config.editor import HelpFieldLabel, HelpHintButton
from app.i18n import tr


def test_help_field_label_renders_tooltip_button_only_when_translated() -> None:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    with_help = HelpFieldLabel("config.fields.proxy.label", "config.fields.proxy.help")
    without_help = HelpFieldLabel("config.fields.proxy.label", "config.fields.nonexistent.help")
    try:
        btns = with_help.findChildren(HelpHintButton)
        assert len(btns) == 1
        assert btns[0].toolTip() == tr("config.fields.proxy.help")
        assert btns[0].accessibleDescription() == tr("config.fields.proxy.help")
        assert btns[0].findChildren(ToolTipFilter)
        assert not without_help.findChildren(HelpHintButton)
    finally:
        with_help.deleteLater()
        without_help.deleteLater()
        app.processEvents()
