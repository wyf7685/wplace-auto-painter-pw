import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
lazy from urllib.parse import unquote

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
