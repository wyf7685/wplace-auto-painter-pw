import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, cast
lazy from urllib.parse import unquote

lazy from app.const import REPOSITORY_URL
lazy from app.i18n import tr

type AlertKind = Literal["note", "tip", "important", "warning", "caution"]

MAX_RELEASE_NOTES_CHARS = 256_000
_NEW_MARKER = "(NEW!!!)"
_COMMENT_ANCHOR_PREFIXES = ("issuecomment-", "discussion_r", "pullrequestreview-")
_TRAILING_URL_PUNCTUATION = ".,;:!?，。；：！？）)】"
_FENCE_RE = re.compile(r"^\s*(?:>\s*)*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_ALERT_RE = re.compile(r"^(\s*>\s*)\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_QUOTE_RE = re.compile(r"^\s*>")
_GITHUB_REPO_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_GITHUB_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/"
    r"(?:(compare)/([^\s/?#]+)"
    r"|(issues|pull|discussions)/([1-9][0-9]*)(?:#([\w-]+))?"
    r"|(commit)/([0-9a-fA-F]{7,40})(?:#[\w-]+)?"
    r"|releases/tag/([^\s/?#]+))/?$",
    re.IGNORECASE,
)
_INLINE_TOKEN_RE = re.compile(
    r"(?P<code>`+[^`]*`+)"
    r"|(?P<md_link>\[(?P<md_label>[^\]]+)\]\((?P<md_url>(?:\([^)\s]*\)|[^)\s])+)\))"
    r"|(?P<angle><(?P<angle_url>https?://[^>]+)>)"
    r"|(?P<bare>(?<![(\[<])https?://[^\s<>\])\"']+)"
    r"|(?P<mention>(?<![\w`/])@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?![\w`]))"
    r"|(?P<issue>(?<![\w`/&#])#[1-9][0-9]{0,6}\b)"
)
_MD_LABEL_ESCAPE_RE = re.compile(r"([\\`\[\]()<>])")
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


def _normalize_markdown(text: str) -> str:
    return text[:MAX_RELEASE_NOTES_CHARS].replace("\r\n", "\n").replace("\r", "\n")


def _iter_markdown_lines(normalized: str) -> Iterator[tuple[int, str, bool]]:
    fence_marker: str | None = None
    for idx, line in enumerate(normalized.split("\n")):
        if (fence_match := _FENCE_RE.match(line)) is not None:
            token = fence_match.group(1)
            stripped = re.sub(r"^\s*(?:>\s*)*", "", line)
            if fence_marker is None:
                fence_marker = token[0] * len(token)
            elif stripped.startswith(fence_marker):
                fence_marker = None
            yield idx, line, True
            continue
        yield idx, line, fence_marker is not None


def _sanitize_label(text: str, *, code: bool = False) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    if code:
        cleaned = cleaned.replace("`", "").replace("[", r"\[").replace("]", r"\]")
        return f"`{cleaned}`" if cleaned else "`link`"
    return _MD_LABEL_ESCAPE_RE.sub(r"\\\1", cleaned)


def _safe_md_url(url: str) -> str:
    return url.replace("(", "%28").replace(")", "%29").replace("]", "%5D")


def shorten_github_url(url: str, *, repository_url: str = "") -> str:
    """Fold GitHub compare, PR/issue, commit, and tag URLs like GitHub Release Notes."""
    safe_target = _safe_md_url(url)
    match = _GITHUB_URL_RE.match(url)
    if match is None:
        return f"[{_sanitize_label(url)}]({safe_target})"

    repo_match = _GITHUB_REPO_RE.match(repository_url.strip())
    local_slug = repo_match.group(1).lower() if repo_match is not None else ""
    target_slug = match.group(1)
    same_repo = bool(local_slug) and target_slug.lower() == local_slug

    def qualify(ref: str, sep: str = "@") -> str:
        return ref if same_repo else f"{target_slug}{sep}{ref}"

    if match.group(2) is not None:
        label = _sanitize_label(qualify(unquote(match.group(3))), code=True)
        return f"[{label}]({safe_target})"

    if match.group(4) is not None:
        anchor = match.group(6) or ""
        suffix = " (comment)" if anchor.startswith(_COMMENT_ANCHOR_PREFIXES) else ""
        ref = f"{match.group(5)}{suffix}"
        raw_label = f"#{ref}" if same_repo else f"{target_slug}#{ref}"
        return f"[{_sanitize_label(raw_label)}]({safe_target})"

    if match.group(7) is not None:
        short_sha = match.group(8)[:7].lower()
        return f"[{_sanitize_label(qualify(short_sha), code=True)}]({safe_target})"

    label = _sanitize_label(qualify(unquote(match.group(9))))
    return f"[{label}]({safe_target})"


def _linkify_line(line: str, repository_url: str) -> str:
    base = repository_url.rstrip("/")

    def replace(match: re.Match[str]) -> str:
        if (code := match.group("code")) is not None:
            return code
        if (md_link := match.group("md_link")) is not None:
            label, url = match.group("md_label"), match.group("md_url")
            if label.strip() == url.strip() and url.lower().startswith(("https://", "http://")):
                return shorten_github_url(url.strip(), repository_url=repository_url)
            return md_link
        if (angle_url := match.group("angle_url")) is not None:
            return shorten_github_url(angle_url, repository_url=repository_url)
        if (bare := match.group("bare")) is not None:
            url = bare.rstrip(_TRAILING_URL_PUNCTUATION)
            return f"{shorten_github_url(url, repository_url=repository_url)}{bare[len(url) :]}"
        if (mention := match.group("mention")) is not None:
            user = mention[1:]
            return f"[@{user}](https://github.com/{user})"
        issue = match.group("issue")
        if issue is not None and base:
            num = issue[1:]
            return f"[#{num}]({base}/issues/{num})"
        return match.group(0)

    return _INLINE_TOKEN_RE.sub(replace, line)


def _strip_new_marker(title: str) -> tuple[str, bool]:
    if _NEW_MARKER.lower() not in title.lower():
        return title.strip(), False
    return re.sub(re.escape(_NEW_MARKER), "", title, flags=re.IGNORECASE).strip(), True


def _transform_unfenced_line(raw_line: str, repo_url: str) -> tuple[str, AlertKind | None]:
    if (alert_match := _ALERT_RE.match(raw_line)) is not None:
        prefix, raw_kind, rest = alert_match.groups()
        typed_kind = cast("AlertKind", raw_kind.lower())
        label = tr(f"update.alert.{typed_kind}")
        tail = _linkify_line(rest.strip(), repo_url) if rest.strip() else ""
        return f"{prefix}**[{label}]** {tail}".rstrip(), typed_kind

    if (heading_match := _HEADING_RE.match(raw_line)) is not None:
        hashes, heading_title = heading_match.groups()
        cleaned_title, _ = _strip_new_marker(heading_title)
        return f"{hashes} {_linkify_line(cleaned_title, repo_url)}", None

    return _linkify_line(raw_line, repo_url), None


def preprocess_release_markdown(markdown: str, *, repository_url: str = "") -> tuple[str, dict[int, AlertKind]]:
    """Enhance release notes Markdown with GitHub URL folding and alert metadata."""
    repo_url = repository_url or REPOSITORY_URL
    out_lines: list[str] = []
    alert_groups: dict[int, AlertKind] = {}
    in_quote_group = False
    quote_group_index = -1

    for _idx, raw_line, in_fence in _iter_markdown_lines(_normalize_markdown(markdown)):
        if in_fence:
            if not _QUOTE_RE.match(raw_line):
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


def _is_important_section(cleaned_title: str, body: str, *, marked_new: bool) -> bool:
    return (
        marked_new
        or _IMPORTANT_TITLE_RE.search(cleaned_title) is not None
        or _IMPORTANT_BODY_RE.search(body) is not None
    )


def parse_release_sections(markdown: str, *, all_title: str) -> list[ReleaseSection]:
    """Split Markdown into navigable sections."""
    normalized = _normalize_markdown(markdown).strip()
    if not normalized:
        return []

    headings = [
        (idx, len(match.group(1)), match.group(2))
        for idx, line, in_fence in _iter_markdown_lines(normalized)
        if not in_fence and (match := _HEADING_RE.match(line)) is not None
    ]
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

    lines = normalized.split("\n")
    preamble = "\n".join(lines[: split_points[0][0]]).strip()
    sections: list[ReleaseSection] = []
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

    overview = ReleaseSection(
        title=all_title,
        markdown=normalized,
        is_important=any(section.is_important for section in sections),
        is_overview=True,
    )
    return [overview, *sections]


def extract_release_summary(markdown: str, *, max_lines: int = 2, max_chars: int = 120) -> str:
    """Extract a concise plain-text summary from release notes Markdown."""
    collected: list[str] = []
    for _idx, raw_line, in_fence in _iter_markdown_lines(_normalize_markdown(markdown)):
        if in_fence:
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or set(stripped) <= {"-", "*", "_"}:
            continue
        if (alert_match := _ALERT_RE.match(stripped)) is not None:
            stripped = alert_match.group(3).strip()
            if not stripped:
                continue
        cleaned = re.sub(r"^(?:>\s*)+", "", stripped)
        cleaned = re.sub(r"^(?:[-*+]\s+|\d+\.\s+)", "", cleaned)
        cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", cleaned)
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
        cleaned = re.sub(r"[*_~`]+", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            collected.append(cleaned)
            if len(collected) >= max_lines:
                break

    summary = " ".join(collected)
    return f"{summary[: max_chars - 1].rstrip()}…" if len(summary) > max_chars else summary
