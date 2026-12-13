import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, override
lazy import contextlib
lazy from urllib.parse import unquote

from qfluentwidgets import TextBrowser
lazy from PySide6.QtCore import QPointF, QRectF, Qt
lazy from PySide6.QtGui import (
    QColor,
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
lazy from qfluentwidgets import isDarkTheme, qconfig, themeColor

lazy from app.const import REPOSITORY_URL
lazy from app.i18n import tr

type AlertKind = Literal["note", "tip", "important", "warning", "caution"]

_NEW_MARKER = "(NEW!!!)"
_ALERT_KIND_MAP: dict[str, AlertKind] = {
    "note": "note",
    "tip": "tip",
    "important": "important",
    "warning": "warning",
    "caution": "caution",
}
_COMMENT_ANCHOR_PREFIXES = ("issuecomment-", "discussion_r", "pullrequestreview-")
_TRAILING_URL_PUNCTUATION = ".,;:!?，。；：！？）)】"
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_ALERT_RE = re.compile(r"^(\s*>\s*)\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_QUOTE_RE = re.compile(r"^\s*>")
_PROTECTED_INLINE_RE = re.compile(r"(`+[^`]*`+|\[[^\]]+\]\([^)]+\)|<https?://[^>]+>)")
_MARKDOWN_LINK_RE = re.compile(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$")
_ANGLE_URL_RE = re.compile(r"^<(https?://[^>]+)>$")
_BARE_URL_RE = re.compile(r"(?<![(\[<])(https?://[^\s<>\])\"']+)")
_GITHUB_REPO_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_GITHUB_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/"
    r"(?:(compare)/([^\s/?#]+)"
    r"|(issues|pull|discussions)/([1-9][0-9]*)(?:#([\w-]+))?"
    r"|(commit)/([0-9a-fA-F]{7,40})(?:#[\w-]+)?"
    r"|releases/tag/([^\s/?#]+))/?$",
    re.IGNORECASE,
)
_MENTION_RE = re.compile(r"(?<![\w`/])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)(?![\w`])")
_ISSUE_RE = re.compile(r"(?<![\w`/&#])#([1-9][0-9]{0,6})\b")
_IMPORTANT_TITLE_RE = re.compile(
    r"(升级|迁移|破坏|注意|警告|重要|必读|upgrade|migration|breaking|important|warning|caution)",
    re.IGNORECASE,
)
_IMPORTANT_BODY_RE = re.compile(r"\[!(IMPORTANT|WARNING|CAUTION)\]", re.IGNORECASE)


@dataclass(frozen=True)
class ReleaseSection:
    title: str
    markdown: str
    is_important: bool = False
    is_overview: bool = False


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _iter_markdown_lines(normalized: str) -> Iterator[tuple[int, str, bool]]:
    fence_marker: str | None = None
    for idx, line in enumerate(normalized.split("\n")):
        fence_match = _FENCE_RE.match(line)
        if fence_match is not None:
            token = fence_match.group(1)
            if fence_marker is None:
                fence_marker = token[0] * len(token)
            elif line.lstrip().startswith(fence_marker):
                fence_marker = None
            yield idx, line, True
            continue
        yield idx, line, fence_marker is not None


def _repo_slug(repository_url: str) -> str:
    match = _GITHUB_REPO_RE.match(repository_url.strip())
    return match.group(1).lower() if match is not None else ""


def _qualify_repo_ref(target_slug: str, ref: str, *, same_repo: bool, separator: str = "@") -> str:
    return ref if same_repo else f"{target_slug}{separator}{ref}"


def shorten_github_url(url: str, *, repository_url: str = "") -> str:
    """Fold GitHub compare, PR/issue, commit, and tag URLs like GitHub Release Notes."""
    match = _GITHUB_URL_RE.match(url)
    if match is None:
        return f"[{url}]({url})"

    target_slug = match.group(1)
    same_repo = bool(repository_url) and target_slug.lower() == _repo_slug(repository_url)

    if match.group(2) is not None:
        label = _qualify_repo_ref(target_slug, unquote(match.group(3)), same_repo=same_repo)
        return f"[`{label}`]({url})"

    if match.group(4) is not None:
        anchor = match.group(6) or ""
        suffix = " (comment)" if anchor.startswith(_COMMENT_ANCHOR_PREFIXES) else ""
        ref = f"{match.group(5)}{suffix}"
        label = f"#{ref}" if same_repo else f"{target_slug}#{ref}"
        return f"[{label}]({url})"

    if match.group(7) is not None:
        short_sha = match.group(8)[:7].lower()
        label = _qualify_repo_ref(target_slug, short_sha, same_repo=same_repo)
        return f"[`{label}`]({url})"

    label = _qualify_repo_ref(target_slug, unquote(match.group(9)), same_repo=same_repo)
    return f"[{label}]({url})"


def _linkify_plain_chunk(chunk: str, repository_url: str) -> str:
    linked = _MENTION_RE.sub(r"[@\1](https://github.com/\1)", chunk)
    if not repository_url:
        return linked
    base = repository_url.rstrip("/")
    return _ISSUE_RE.sub(rf"[#\1]({base}/issues/\1)", linked)


def _linkify_bare_url_chunk(chunk: str, repository_url: str) -> str:
    url = chunk.rstrip(_TRAILING_URL_PUNCTUATION)
    trailing = chunk[len(url) :]
    return f"{shorten_github_url(url, repository_url=repository_url)}{trailing}"


def _linkify_segment(segment: str, repository_url: str) -> str:
    parts = _BARE_URL_RE.split(segment)
    return "".join(
        _linkify_bare_url_chunk(chunk, repository_url) if idx % 2 == 1 else _linkify_plain_chunk(chunk, repository_url)
        for idx, chunk in enumerate(parts)
    )


def _format_protected_token(token: str, repository_url: str) -> str:
    angle_match = _ANGLE_URL_RE.match(token)
    if angle_match is not None:
        return shorten_github_url(angle_match.group(1), repository_url=repository_url)

    link_match = _MARKDOWN_LINK_RE.match(token)
    if link_match is None:
        return token
    label, url = link_match.groups()
    if label.strip() == url.strip():
        return shorten_github_url(url.strip(), repository_url=repository_url)
    return token


def _linkify_outside_protected(line: str, repository_url: str) -> str:
    parts = _PROTECTED_INLINE_RE.split(line)
    return "".join(
        _format_protected_token(part, repository_url) if index % 2 == 1 else _linkify_segment(part, repository_url)
        for index, part in enumerate(parts)
    )


def _strip_new_marker(title: str) -> tuple[str, bool]:
    if _NEW_MARKER.lower() not in title.lower():
        return title.strip(), False
    cleaned = re.sub(re.escape(_NEW_MARKER), "", title, flags=re.IGNORECASE).strip()
    return cleaned, True


def _transform_unfenced_line(raw_line: str, repo_url: str) -> tuple[str, AlertKind | None]:
    alert_match = _ALERT_RE.match(raw_line)
    if alert_match is not None:
        prefix, raw_kind, rest = alert_match.groups()
        typed_kind = _ALERT_KIND_MAP.get(raw_kind.lower())
        if typed_kind is not None:
            label = tr(f"update.alert.{typed_kind}")
            tail = _linkify_outside_protected(rest.strip(), repo_url) if rest.strip() else ""
            return f"{prefix}**[{label}]** {tail}".rstrip(), typed_kind

    heading_match = _HEADING_RE.match(raw_line)
    if heading_match is not None:
        hashes, heading_title = heading_match.groups()
        cleaned_title, _ = _strip_new_marker(heading_title)
        return f"{hashes} {_linkify_outside_protected(cleaned_title, repo_url)}", None

    return _linkify_outside_protected(raw_line, repo_url), None


def preprocess_release_markdown(markdown: str, *, repository_url: str = "") -> tuple[str, dict[int, AlertKind]]:
    """Enhance release notes Markdown with GitHub URL folding and alert metadata."""
    repo_url = repository_url or REPOSITORY_URL
    out_lines: list[str] = []
    alert_groups: dict[int, AlertKind] = {}
    in_quote_group = False
    quote_group_index = -1

    for _idx, raw_line, in_fence in _iter_markdown_lines(_normalize_newlines(markdown)):
        if in_fence:
            in_quote_group = False
            out_lines.append(raw_line)
            continue

        is_quote = _QUOTE_RE.match(raw_line) is not None
        if is_quote and not in_quote_group:
            in_quote_group = True
            quote_group_index += 1
        elif not is_quote:
            in_quote_group = False

        transformed, alert_kind = _transform_unfenced_line(raw_line, repo_url)
        if alert_kind is not None:
            alert_groups[quote_group_index] = alert_kind
        out_lines.append(transformed)

    return "\n".join(out_lines), alert_groups


def _collect_headings(normalized: str) -> list[tuple[int, int, str]]:
    headings: list[tuple[int, int, str]] = []
    for idx, line, in_fence in _iter_markdown_lines(normalized):
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match is not None:
            headings.append((idx, len(match.group(1)), match.group(2)))
    return headings


def _is_important_section(cleaned_title: str, body: str, *, marked_new: bool) -> bool:
    if marked_new:
        return True
    if _IMPORTANT_TITLE_RE.search(cleaned_title) is not None:
        return True
    return _IMPORTANT_BODY_RE.search(body) is not None


def _build_split_sections(
    lines: list[str], split_points: list[tuple[int, str]], all_title: str
) -> list[ReleaseSection]:
    sections: list[ReleaseSection] = []
    preamble = "\n".join(lines[: split_points[0][0]]).strip()
    for pos, (start_idx, raw_title) in enumerate(split_points):
        end_idx = split_points[pos + 1][0] if pos + 1 < len(split_points) else len(lines)
        chunk = "\n".join(lines[start_idx:end_idx]).strip()
        if pos == 0 and preamble:
            chunk = f"{preamble}\n\n{chunk}"
        cleaned_title, marked_new = _strip_new_marker(raw_title)
        sections.append(
            ReleaseSection(
                title=cleaned_title or all_title,
                markdown=chunk,
                is_important=_is_important_section(cleaned_title, chunk, marked_new=marked_new),
            )
        )
    return sections


def parse_release_sections(markdown: str, *, all_title: str) -> list[ReleaseSection]:
    """Split Markdown into navigable sections."""
    normalized = _normalize_newlines(markdown).strip()
    if not normalized:
        return []

    headings = _collect_headings(normalized)
    if not headings:
        important = _IMPORTANT_BODY_RE.search(normalized) is not None
        return [ReleaseSection(title=all_title, markdown=normalized, is_important=important, is_overview=True)]

    counts = {level: sum(1 for _, h_level, _ in headings if h_level == level) for level in (1, 2, 3)}
    split_level = next((level for level in (1, 2, 3) if counts[level] >= 2), headings[0][1])
    split_points = [(idx, raw_title) for idx, level, raw_title in headings if level == split_level]

    if len(split_points) < 2:
        cleaned_title, marked_new = _strip_new_marker(split_points[0][1])
        return [
            ReleaseSection(
                title=cleaned_title or all_title,
                markdown=normalized,
                is_important=_is_important_section(cleaned_title, normalized, marked_new=marked_new),
                is_overview=True,
            )
        ]

    sections = _build_split_sections(normalized.split("\n"), split_points, all_title)
    overview = ReleaseSection(
        title=all_title,
        markdown=normalized,
        is_important=any(section.is_important for section in sections),
        is_overview=True,
    )
    return [overview, *sections]


def _clean_summary_line(raw_line: str) -> str:
    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#") or set(stripped) <= {"-", "*", "_"}:
        return ""

    alert_match = _ALERT_RE.match(stripped)
    if alert_match is not None:
        stripped = alert_match.group(3).strip()
        if not stripped:
            return ""

    cleaned = re.sub(r"^(?:>\s*)+", "", stripped)
    cleaned = re.sub(r"^(?:[-*+]\s+|\d+\.\s+)", "", cleaned)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"[*_~`]+", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_release_summary(markdown: str, *, max_lines: int = 2, max_chars: int = 120) -> str:
    """Extract a concise plain-text summary from release notes Markdown."""
    collected: list[str] = []
    for _idx, raw_line, in_fence in _iter_markdown_lines(_normalize_newlines(markdown)):
        if in_fence:
            continue
        cleaned = _clean_summary_line(raw_line)
        if not cleaned:
            continue
        collected.append(cleaned)
        if len(collected) >= max_lines:
            break

    summary = " ".join(collected)
    if len(summary) > max_chars:
        return summary[: max_chars - 1].rstrip() + "…"
    return summary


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
    """GitHub-inspired Fluent Markdown viewer with rounded code pills, folded links, and heading dividers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._raw_markdown = ""
        self._empty_placeholder = ""
        self._alert_groups: dict[int, AlertKind] = {}
        self.setOpenExternalLinks(True)
        self._apply_surface_style()
        qconfig.themeChanged.connect(self._refresh_theme)
        self.destroyed.connect(self._disconnect_theme)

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
        link_pill_bg = QColor(56, 139, 253, 36) if dark else QColor(9, 105, 218, 22)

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
