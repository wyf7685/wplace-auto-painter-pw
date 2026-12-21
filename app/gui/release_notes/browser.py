from dataclasses import dataclass
from typing import override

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
    QTextLine,
)
lazy from PySide6.QtWidgets import QWidget
lazy from qfluentwidgets import isDarkTheme, themeColor

lazy from app.i18n import LocalizedText

from ..theme import colors
lazy from ..theme import ThemeContext, bind_theme, current_theme
lazy from .parsing import AlertKind, preprocess_release_markdown

_BODY_COLOR = colors.ColorPair("#24292f", "#e6edf3")


def is_safe_https_url(url: str | QUrl) -> bool:
    if isinstance(url, str):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
            return False
        url = QUrl(url)
    return url.isValid() and url.scheme().lower() == "https" and bool(url.host()) and "@" not in url.authority()


def open_safe_https_url(url: str | QUrl) -> bool:
    if not is_safe_https_url(url):
        return False
    return QDesktopServices.openUrl(QUrl(url) if isinstance(url, str) else url)


def _quote_bar_color(kind: AlertKind | None, *, dark: bool) -> QColor:
    if kind in {"warning", "caution"}:
        return QColor("#d29922" if dark else "#bf8700")
    if kind in {"important", "note", "tip"}:
        accent = QColor(themeColor())
        return accent.lighter(115) if dark else accent
    return QColor("#484f58" if dark else "#d0d7de")


@dataclass(frozen=True)
class _DocumentPalette:
    heading: QColor
    body: QColor
    placeholder: QColor
    quote: QColor
    inline_code: QColor
    code_block_bg: QColor
    code_block_fg: QColor
    link: QColor
    fixed_font: QFont

    @classmethod
    def current(cls) -> _DocumentPalette:
        theme = current_theme()
        fixed_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        fixed_font.setPointSizeF(9.6)
        fixed_font.setFixedPitch(True)
        return cls(
            heading=QColor(theme.choose("#1f2328", "#f0f6fc")),
            body=QColor(theme.color(_BODY_COLOR)),
            placeholder=QColor(theme.color(colors.TEXT_MUTED)),
            quote=QColor(theme.choose("#4b5563", "#c9d1d9")),
            inline_code=QColor(theme.choose("#1f2328", "#e6edf3")),
            code_block_bg=QColor(theme.choose("#eaeef2", "#181c22")),
            code_block_fg=QColor(theme.choose("#1f2328", "#e6edf3")),
            link=QColor(theme.choose("#085ec4", "#6cb6ff")),
            fixed_font=fixed_font,
        )


def _is_code_block(bf: QTextBlockFormat) -> bool:
    if bf.hasProperty(QTextFormat.Property.BlockCodeFence):
        return True
    return bf.nonBreakableLines()


def _configure_block_format(
    block: QTextBlock,
    palette: _DocumentPalette,
    *,
    first_heading: bool,
) -> tuple[QTextBlockFormat, QColor, bool]:
    bf = QTextBlockFormat(block.blockFormat())
    proportional = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
    heading_level = bf.headingLevel()
    quote_level = bf.intProperty(QTextFormat.Property.BlockQuoteLevel)

    if heading_level > 0:
        bf.setTopMargin(4.0 if first_heading else (16.0 if heading_level <= 2 else 11.0))
        bf.setBottomMargin(13.0 if heading_level <= 2 else 5.0)
        bf.setLineHeight(130, proportional)
        return bf, palette.heading, False

    if _is_code_block(bf):
        bf.setTopMargin(6.0)
        bf.setBottomMargin(6.0)
        bf.setLeftMargin(12.0)
        bf.setRightMargin(12.0)
        bf.setBackground(palette.code_block_bg)
        return bf, palette.code_block_fg, False

    if quote_level > 0:
        bf.setTopMargin(5.0)
        bf.setBottomMargin(7.0)
        bf.setLeftMargin(14.0 * quote_level)
        bf.setRightMargin(8.0)
        bf.setLineHeight(144, proportional)
        return bf, palette.quote, False

    in_list = block.textList() is not None
    bf.setTopMargin(3.0)
    bf.setBottomMargin(5.0 if in_list else 8.0)
    bf.setLineHeight(144 if in_list else 146, proportional)
    still_first = first_heading and not in_list and not block.text().strip()
    return bf, palette.body, still_first


def _build_fragment_format(
    source_format: QTextCharFormat,
    palette: _DocumentPalette,
    *,
    heading_level: int,
    code_block: bool,
    block_fg: QColor,
) -> QTextCharFormat:
    cf = QTextCharFormat(source_format)
    if heading_level > 0:
        cf.setFontPointSize({1: 15.5, 2: 13.5}.get(heading_level, 11.5))
        cf.setFontWeight(QFont.Weight.Bold if heading_level <= 2 else QFont.Weight.DemiBold)
        cf.setForeground(palette.link if cf.isAnchor() else block_fg)
        return cf

    if code_block:
        cf.setFont(palette.fixed_font)
        cf.setForeground(palette.code_block_fg)
        return cf

    if cf.fontFixedPitch():
        cf.setFont(palette.fixed_font)
    if cf.isAnchor():
        cf.setForeground(palette.link)
        cf.setFontUnderline(True)
    else:
        cf.setForeground(palette.inline_code if cf.fontFixedPitch() else block_fg)
    return cf


def _apply_block_fragments(
    cursor: QTextCursor,
    block: QTextBlock,
    palette: _DocumentPalette,
    *,
    block_fg: QColor,
) -> None:
    bf = block.blockFormat()
    heading_level = bf.headingLevel()
    code_block = _is_code_block(bf)
    fragment_edits: list[tuple[int, int, QTextCharFormat]] = []

    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid():
            cf = _build_fragment_format(
                fragment.charFormat(),
                palette,
                heading_level=heading_level,
                code_block=code_block,
                block_fg=block_fg,
            )
            fragment_edits.append((fragment.position(), fragment.position() + fragment.length(), cf))
        iterator += 1

    for start, end, char_format in fragment_edits:
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        cursor.setCharFormat(char_format)


def _apply_document_styles(document: QTextDocument) -> None:
    palette = _DocumentPalette.current()
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    try:
        block = document.begin()
        first_heading = True
        while block.isValid():
            bf, block_fg, first_heading = _configure_block_format(block, palette, first_heading=first_heading)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(bf)
            _apply_block_fragments(cursor, block, palette, block_fg=block_fg)
            block = block.next()
    finally:
        cursor.endEditBlock()


def _cursor_x(line: QTextLine, index: int) -> float:
    raw = line.cursorToX(index)
    if isinstance(raw, tuple) and raw and isinstance(raw[0], int | float):
        return float(raw[0])
    return 0.0


def _fragment_pills_on_block(
    block: QTextBlock,
    block_rect: QRectF,
    rel_start: int,
    rel_end: int,
    *,
    is_link: bool,
) -> list[tuple[QRectF, bool]]:
    text_layout = block.layout()
    if text_layout is None:
        return []

    pills: list[tuple[QRectF, bool]] = []
    for line_idx in range(text_layout.lineCount()):
        line = text_layout.lineAt(line_idx)
        seg_start = max(rel_start, line.textStart())
        seg_end = min(rel_end, line.textStart() + line.textLength())
        if seg_end <= seg_start:
            continue
        x1 = _cursor_x(line, seg_start)
        x2 = _cursor_x(line, seg_end)
        left = block_rect.left() + min(x1, x2) - 3.5
        width = abs(x2 - x1) + 7.0
        top = block_rect.top() + line.y() + 1.5
        height = max(14.0, line.height() - 3.0)
        pills.append((QRectF(left, top, width, height), is_link))
    return pills


@dataclass
class _QuoteSpanTracker:
    margin: float
    dark: bool
    alert_groups: dict[int, AlertKind]
    bars: list[tuple[QRectF, QColor]]
    active: bool = False
    group_index: int = -1
    top: float = 0.0
    bottom: float = 0.0
    color: QColor | None = None

    def feed(self, quote_level: int, rect: QRectF) -> None:
        if quote_level > 0:
            if not self.active:
                self.active = True
                self.group_index += 1
                self.top = rect.top()
                self.color = _quote_bar_color(self.alert_groups.get(self.group_index), dark=self.dark)
            self.bottom = rect.bottom()
            return
        self.flush()

    def flush(self) -> None:
        if not self.active or self.color is None:
            self.active = False
            return
        bar_rect = QRectF(self.margin + 1.0, self.top + 1.0, 3.0, max(8.0, self.bottom - self.top - 2.0))
        self.bars.append((bar_rect, self.color))
        self.active = False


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
        self._empty_placeholder: LocalizedText | None = None
        self._alert_groups: dict[int, AlertKind] = {}
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(open_safe_https_url)
        bind_theme(self)

    @override
    def setSource(self, name: QUrl | str, /, type: QTextDocument.ResourceType | int = 0) -> None:
        # Never allow Markdown anchors to navigate to local filesystem documents.
        return

    @override
    def loadResource(self, type: int, name: QUrl | str, /) -> object:
        # Block local file and UNC/SMB resource fetches triggered by embedded images or HTML.
        return None

    def _apply_theme(self, theme: ThemeContext) -> None:
        bg = theme.color(colors.SURFACE_SUBTLE)
        fg = theme.color(_BODY_COLOR)
        self.setStyleSheet(
            f"TextBrowser {{ background-color: {bg}; color: {fg}; border: none; border-radius: 8px; padding: 2px; }}"
        )
        self.viewport().setStyleSheet("background: transparent;")
        if self._raw_markdown or self._empty_placeholder:
            self._rerender_preserving_view()

    def clear_markdown(self) -> None:
        self._raw_markdown = ""
        self._empty_placeholder = None
        self._alert_groups = {}
        self.clear()

    def set_markdown(self, markdown: str, *, empty_placeholder: LocalizedText | None = None) -> None:
        self._raw_markdown = markdown.strip()
        self._empty_placeholder = empty_placeholder
        self._render()

    def retranslate(self) -> None:
        if not self._alert_groups and (self._raw_markdown or self._empty_placeholder is None):
            return

        self._rerender_preserving_view()

    def _rerender_preserving_view(self) -> None:
        # Localized alert prefixes can change length. Anchor the remaining text to the block end.
        document = self.document()
        cursor = self.textCursor()
        scroll = self.verticalScrollBar().value()

        def bookmark(position: int) -> tuple[int, int | None]:
            block = document.findBlock(position)
            distance = None if position == block.position() else block.position() + block.length() - position
            return block.blockNumber(), distance

        def restore(mark: tuple[int, int | None]) -> int:
            number, distance = mark
            block = document.findBlockByNumber(number)
            if not block.isValid():
                return document.characterCount() - 1
            if distance is None:
                return block.position()
            return block.position() + max(0, block.length() - distance)

        anchor, position = bookmark(cursor.anchor()), bookmark(cursor.position())
        self._render()
        cursor.setPosition(restore(anchor))
        cursor.setPosition(restore(position), QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.verticalScrollBar().setValue(scroll)

    def _render(self) -> None:
        self.document().setDocumentMargin(16.0)
        if not self._raw_markdown:
            self._alert_groups = {}
            self.setPlainText(self._empty_placeholder.resolve() if self._empty_placeholder is not None else "")
            if self._empty_placeholder is not None:
                palette = _DocumentPalette.current()
                cursor = QTextCursor(self.document())
                cursor.select(QTextCursor.SelectionType.Document)
                fmt = QTextCharFormat()
                fmt.setForeground(palette.placeholder)
                cursor.mergeCharFormat(fmt)
            self.viewport().update()
            return
        processed, self._alert_groups = preprocess_release_markdown(self._raw_markdown)
        self.setMarkdown(processed)
        _apply_document_styles(self.document())
        self.viewport().update()

    def _collect_inline_code_pills(self, block: QTextBlock, block_rect: QRectF) -> list[tuple[QRectF, bool]]:
        pills: list[tuple[QRectF, bool]] = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.charFormat().fontFixedPitch():
                rel_start = fragment.position() - block.position()
                rel_end = rel_start + fragment.length()
                pills.extend(
                    _fragment_pills_on_block(
                        block,
                        block_rect,
                        rel_start,
                        rel_end,
                        is_link=fragment.charFormat().isAnchor(),
                    )
                )
            iterator += 1
        return pills

    def _build_paint_plan(self, offset: QPointF, vh: float, *, dark: bool) -> _PaintPlan:
        doc = self.document()
        doc_layout = doc.documentLayout()
        tracker = _QuoteSpanTracker(doc.documentMargin(), dark, self._alert_groups, [])
        pills: list[tuple[QRectF, bool]] = []
        dividers: list[float] = []

        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            rect = doc_layout.blockBoundingRect(block).translated(offset)
            tracker.feed(bf.intProperty(QTextFormat.Property.BlockQuoteLevel), rect)

            if rect.bottom() >= -20.0 and rect.top() <= vh + 20.0:
                heading_level = bf.headingLevel()
                if heading_level in (1, 2):
                    dividers.append(rect.bottom() + 6.0)
                elif heading_level == 0 and not _is_code_block(bf):
                    pills.extend(self._collect_inline_code_pills(block, rect))
            block = block.next()

        tracker.flush()
        return _PaintPlan(pills=pills, quote_bars=tracker.bars, dividers=dividers)

    def _paint_underlays(self, plan: _PaintPlan, vh: float, *, dark: bool) -> None:
        if not plan.pills and not plan.quote_bars:
            return
        pill_bg = QColor(255, 255, 255, 24) if dark else QColor(175, 184, 193, 56)
        link_pill_bg = QColor(56, 139, 253, 32) if dark else QColor(9, 105, 218, 18)

        painter = QPainter(self.viewport())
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

    def _paint_dividers(self, dividers: list[float], vw: float, vh: float, *, dark: bool) -> None:
        if not dividers:
            return
        margin = self.document().documentMargin()
        right_x = max(margin, vw - margin)
        painter = QPainter(self.viewport())
        pen = QPen(QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 24))
        pen.setWidthF(1.0)
        painter.setPen(pen)
        for y in dividers:
            if 0.0 <= y <= vh:
                painter.drawLine(QPointF(margin, y), QPointF(right_x, y))
        painter.end()

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        viewport = self.viewport()
        vw = float(viewport.width())
        vh = float(viewport.height())
        offset = QPointF(-float(self.horizontalScrollBar().value()), -float(self.verticalScrollBar().value()))
        dark = isDarkTheme()

        plan = self._build_paint_plan(offset, vh, dark=dark)
        self._paint_underlays(plan, vh, dark=dark)
        super().paintEvent(e)
        self._paint_dividers(plan.dividers, vw, vh, dark=dark)
