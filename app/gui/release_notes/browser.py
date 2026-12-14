from dataclasses import dataclass
from typing import override
lazy import contextlib
lazy from collections.abc import Iterator

from qfluentwidgets import TextBrowser
lazy from PySide6.QtCore import QPointF, QRectF, Qt, QUrl
lazy from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QPainter,
    QPaintEvent,
    QPen,
    QTextBlock,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFragment,
    QTextLine,
)
lazy from PySide6.QtWidgets import QWidget
lazy from qfluentwidgets import isDarkTheme, qconfig, themeColor

lazy from app.i18n import tr

lazy from .parsing import AlertKind, preprocess_release_markdown

_ALERT_KINDS: tuple[AlertKind, ...] = ("note", "tip", "important", "warning", "caution")


def is_safe_https_url(url: QUrl) -> bool:
    return url.isValid() and not url.isRelative() and url.scheme().lower() == "https" and bool(url.host())


def open_safe_https_url(url: str | QUrl) -> bool:
    target = QUrl(url) if isinstance(url, str) else url
    return QDesktopServices.openUrl(target) if is_safe_https_url(target) else False


def _quote_bar_color(kind: AlertKind | None, *, dark: bool) -> QColor:
    if kind in {"warning", "caution"}:
        return QColor("#d29922" if dark else "#bf8700")
    if kind in {"important", "note", "tip"}:
        accent = QColor(themeColor())
        return accent.lighter(115) if dark else accent
    return QColor("#484f58" if dark else "#d0d7de")


def _detect_alert_prefix(text: str) -> AlertKind | None:
    stripped = text.lstrip()
    for kind in _ALERT_KINDS:
        if stripped.startswith(f"[{tr(f'update.alert.{kind}')}]"):
            return kind
    return None


def _iter_fragments(block: QTextBlock) -> Iterator[QTextFragment]:
    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid():
            yield fragment
        iterator += 1


def _cursor_x(line: QTextLine, index: int) -> float:
    raw = line.cursorToX(index)
    if isinstance(raw, tuple) and raw and isinstance(raw[0], int | float):
        return float(raw[0])
    return 0.0


@dataclass(frozen=True)
class _DocumentPalette:
    heading: QColor
    body: QColor
    quote: QColor
    inline_code: QColor
    code_block_bg: QColor
    code_block_fg: QColor
    link: QColor
    fixed_font: QFont

    @classmethod
    def current(cls) -> _DocumentPalette:
        dark = isDarkTheme()
        fixed_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        fixed_font.setPointSizeF(9.6)
        fixed_font.setFixedPitch(True)
        return cls(
            heading=QColor("#f0f6fc" if dark else "#1f2328"),
            body=QColor("#e6edf3" if dark else "#24292f"),
            quote=QColor("#c9d1d9" if dark else "#4b5563"),
            inline_code=QColor("#e6edf3" if dark else "#1f2328"),
            code_block_bg=QColor("#181c22" if dark else "#eaeef2"),
            code_block_fg=QColor("#e6edf3" if dark else "#1f2328"),
            link=QColor("#4493f8" if dark else "#0969da"),
            fixed_font=fixed_font,
        )


def _is_code_block(bf: QTextBlockFormat) -> bool:
    return bf.hasProperty(QTextFormat.Property.BlockCodeFence) or bf.nonBreakableLines()


def _apply_document_styles(document: QTextDocument) -> None:
    palette = _DocumentPalette.current()
    proportional = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        block = document.begin()
        first_heading = True
        while block.isValid():
            bf = QTextBlockFormat(block.blockFormat())
            heading_level = bf.headingLevel()
            code_block = _is_code_block(bf)
            quote_level = bf.intProperty(QTextFormat.Property.BlockQuoteLevel)

            if heading_level > 0:
                bf.setTopMargin(4.0 if first_heading else (16.0 if heading_level <= 2 else 11.0))
                bf.setBottomMargin(13.0 if heading_level <= 2 else 5.0)
                bf.setLineHeight(130, proportional)
                block_fg, first_heading = palette.heading, False
            elif code_block:
                bf.setTopMargin(6.0)
                bf.setBottomMargin(6.0)
                bf.setLeftMargin(12.0)
                bf.setRightMargin(12.0)
                bf.setBackground(palette.code_block_bg)
                block_fg, first_heading = palette.code_block_fg, False
            elif quote_level > 0:
                bf.setTopMargin(5.0)
                bf.setBottomMargin(7.0)
                bf.setLeftMargin(14.0 * quote_level)
                bf.setRightMargin(8.0)
                bf.setLineHeight(144, proportional)
                block_fg, first_heading = palette.quote, False
            else:
                in_list = block.textList() is not None
                bf.setTopMargin(3.0)
                bf.setBottomMargin(5.0 if in_list else 8.0)
                bf.setLineHeight(144 if in_list else 146, proportional)
                block_fg = palette.body
                first_heading = first_heading and not in_list and not block.text().strip()

            cursor.setPosition(block.position())
            cursor.setBlockFormat(bf)

            edits: list[tuple[int, int, QTextCharFormat]] = []
            for fragment in _iter_fragments(block):
                cf = QTextCharFormat(fragment.charFormat())
                if heading_level > 0:
                    cf.setFontPointSize({1: 15.5, 2: 13.5}.get(heading_level, 11.5))
                    cf.setFontWeight(QFont.Weight.Bold if heading_level <= 2 else QFont.Weight.DemiBold)
                    cf.setForeground(palette.link if cf.isAnchor() else block_fg)
                elif code_block:
                    cf.setFont(palette.fixed_font)
                    cf.setForeground(palette.code_block_fg)
                else:
                    if cf.fontFixedPitch():
                        cf.setFont(palette.fixed_font)
                    if cf.isAnchor():
                        cf.setForeground(palette.link)
                        cf.setFontUnderline(True)
                    else:
                        cf.setForeground(palette.inline_code if cf.fontFixedPitch() else block_fg)
                edits.append((fragment.position(), fragment.position() + fragment.length(), cf))

            for start, end, char_format in edits:
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(char_format)
            block = block.next()
    finally:
        cursor.endEditBlock()


@dataclass(frozen=True)
class _PaintPlan:
    pills: list[tuple[QRectF, bool]]
    quote_bars: list[tuple[QRectF, QColor]]
    dividers: list[float]


class StyledMarkdownBrowser(TextBrowser):
    """GitHub-inspired Fluent Markdown viewer with safe HTTPS navigation and zero-click resource isolation."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._raw_markdown = ""
        self._empty_placeholder = ""
        self._alert_groups: dict[int, AlertKind] = {}
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(open_safe_https_url)
        self._apply_surface_style()
        qconfig.themeChanged.connect(self._refresh_theme)
        self.destroyed.connect(self._disconnect_theme)

    @override
    def setSource(self, name: QUrl | str, /, type: QTextDocument.ResourceType | int = 0) -> None:
        # Never allow Markdown anchors to navigate to local filesystem documents.
        return

    @override
    def loadResource(self, type: int, name: QUrl | str, /) -> object:
        # Block local file and UNC/SMB resource fetches triggered by embedded images or HTML.
        return None

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._refresh_theme)

    def _apply_surface_style(self) -> None:
        bg = "rgba(255, 255, 255, 0.035)" if isDarkTheme() else "rgba(0, 0, 0, 0.024)"
        self.setStyleSheet(f"TextBrowser {{ background-color: {bg}; border: none; border-radius: 8px; padding: 2px; }}")
        self.viewport().setStyleSheet("background: transparent;")

    def _refresh_theme(self, *_args: object) -> None:
        self._apply_surface_style()
        if self._raw_markdown or self._empty_placeholder:
            self._render()

    def clear_markdown(self) -> None:
        self._raw_markdown = ""
        self._empty_placeholder = ""
        self._alert_groups = {}
        self.clear()

    def set_markdown(self, markdown: str, *, empty_placeholder: str = "") -> None:
        self._raw_markdown = markdown.strip()
        self._empty_placeholder = empty_placeholder
        self._render()

    def _render(self) -> None:
        source = self._raw_markdown or self._empty_placeholder
        if not source:
            self._alert_groups = {}
            self.clear()
            return
        processed, self._alert_groups = preprocess_release_markdown(source)
        self.document().setDocumentMargin(16.0)
        self.setMarkdown(processed)
        _apply_document_styles(self.document())
        self.viewport().update()

    def _collect_inline_code_pills(self, block: QTextBlock, block_rect: QRectF) -> list[tuple[QRectF, bool]]:
        text_layout = block.layout()
        if text_layout is None:
            return []
        pills: list[tuple[QRectF, bool]] = []
        for fragment in _iter_fragments(block):
            cf = fragment.charFormat()
            if not cf.fontFixedPitch():
                continue
            rel_start = fragment.position() - block.position()
            rel_end = rel_start + fragment.length()
            is_link = cf.isAnchor()
            for line_idx in range(text_layout.lineCount()):
                line = text_layout.lineAt(line_idx)
                seg_start = max(rel_start, line.textStart())
                seg_end = min(rel_end, line.textStart() + line.textLength())
                if seg_end <= seg_start:
                    continue
                x1 = _cursor_x(line, seg_start)
                x2 = _cursor_x(line, seg_end)
                pills.append(
                    (
                        QRectF(
                            block_rect.left() + min(x1, x2) - 3.5,
                            block_rect.top() + line.y() + 1.5,
                            abs(x2 - x1) + 7.0,
                            max(14.0, line.height() - 3.0),
                        ),
                        is_link,
                    )
                )
        return pills

    def _build_paint_plan(self, offset: QPointF, vh: float, *, dark: bool) -> _PaintPlan:
        doc = self.document()
        doc_layout = doc.documentLayout()
        margin = doc.documentMargin()
        pills: list[tuple[QRectF, bool]] = []
        quote_bars: list[tuple[QRectF, QColor]] = []
        dividers: list[float] = []

        active_quote = False
        group_index = -1
        quote_top = 0.0
        quote_bottom = 0.0
        quote_color = _quote_bar_color(None, dark=dark)

        def flush_quote() -> None:
            nonlocal active_quote
            if active_quote:
                bar_rect = QRectF(margin + 1.0, quote_top + 1.0, 3.0, max(8.0, quote_bottom - quote_top - 2.0))
                quote_bars.append((bar_rect, quote_color))
                active_quote = False

        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            rect = doc_layout.blockBoundingRect(block).translated(offset)
            quote_level = bf.intProperty(QTextFormat.Property.BlockQuoteLevel)
            if quote_level > 0:
                detected_alert = _detect_alert_prefix(block.text())
                # MD4C omits empty blocks between consecutive blockquotes; split when a new alert header starts.
                if active_quote and detected_alert is not None:
                    flush_quote()
                if not active_quote:
                    active_quote = True
                    group_index += 1
                    quote_top = rect.top()
                    kind = detected_alert if detected_alert is not None else self._alert_groups.get(group_index)
                    quote_color = _quote_bar_color(kind, dark=dark)
                quote_bottom = rect.bottom()
            else:
                flush_quote()

            if rect.bottom() >= -20.0 and rect.top() <= vh + 20.0:
                heading_level = bf.headingLevel()
                if heading_level in (1, 2):
                    dividers.append(rect.bottom() + 6.0)
                elif heading_level == 0 and not _is_code_block(bf):
                    pills.extend(self._collect_inline_code_pills(block, rect))
            block = block.next()

        flush_quote()
        return _PaintPlan(pills=pills, quote_bars=quote_bars, dividers=dividers)

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        viewport = self.viewport()
        vw, vh = float(viewport.width()), float(viewport.height())
        offset = QPointF(-float(self.horizontalScrollBar().value()), -float(self.verticalScrollBar().value()))
        dark = isDarkTheme()
        plan = self._build_paint_plan(offset, vh, dark=dark)

        if plan.pills or plan.quote_bars:
            pill_bg = QColor(255, 255, 255, 24) if dark else QColor(175, 184, 193, 56)
            link_pill_bg = QColor(56, 139, 253, 36) if dark else QColor(9, 105, 218, 22)
            painter = QPainter(viewport)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            for bar_rect, bar_color in plan.quote_bars:
                if bar_rect.bottom() >= 0.0 and bar_rect.top() <= vh:
                    painter.setBrush(bar_color)
                    painter.drawRoundedRect(bar_rect, 1.5, 1.5)
            for pill_rect, is_link in plan.pills:
                painter.setBrush(link_pill_bg if is_link else pill_bg)
                painter.drawRoundedRect(pill_rect, 4.0, 4.0)
            painter.end()

        super().paintEvent(e)

        if plan.dividers:
            margin = self.document().documentMargin()
            right_x = max(margin, vw - margin)
            painter = QPainter(viewport)
            pen = QPen(QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 24))
            pen.setWidthF(1.0)
            painter.setPen(pen)
            for y in plan.dividers:
                if 0.0 <= y <= vh:
                    painter.drawLine(QPointF(margin, y), QPointF(right_x, y))
            painter.end()
