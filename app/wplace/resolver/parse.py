import posixpath
import re

from app.exception import ResolveFailed

from .cache import Chunks
lazy from ..script_data import ModuleReference

PATTERN_PAINT_FN = re.compile(r"await\s+(?P<name>[a-zA-Z0-9_$]+)\.paint\s*\(")


def find_paint_fn(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_PAINT_FN)
    if found is None:
        raise ResolveFailed("paint function object not found")
    chunk_path, match = found
    obj_name = match.group("name")

    pattern = (
        r"import\s*\{[^}]*?\b(?P<source>[a-zA-Z0-9_$]+)\s+as\s+"
        + re.escape(obj_name)
        + r"[^}]*?\}\s*from\s*[\"'](?P<chunk>[^\"']+)[\"'];"
    )
    match = re.search(pattern, chunks.read(chunk_path))
    if match is None:
        raise ResolveFailed("import source for paint function object not found")

    source_name = match.group("source")
    source_chunk = match.group("chunk")
    # This is a module URL, not a local filesystem lookup, but discovered chunks
    # mirror the site's immutable graph; a missing file points to a broken parse.
    source_chunk_path = posixpath.normpath(posixpath.join(posixpath.dirname(chunk_path), source_chunk))
    if not chunks.path(source_chunk_path).is_file():
        raise ResolveFailed(f"import source chunk not found: {source_chunk_path}")

    return ModuleReference(export_name=source_name, module_path=chunks.url(source_chunk_path))


PATTERN_WORKER_FN = re.compile(
    r"(?:async\s+)?function\s+(?P<name>[a-zA-Z0-9_$]+)\((?P<arg>[a-zA-Z0-9_$]+)\)\s*\{\s*"
    r"(?:return|await)\s+[a-zA-Z0-9_$]+\(\{\s*type:\s*(?P<quote>['\"`])paintPixels(?P=quote),"
    r"\s*data:\s*(?P=arg)\s*\}\)"
)
PATTERN_EXPORT_BLOCK = re.compile(r"export\s*\{(?P<entries>[^}]*)\};")
PATTERN_EXPORT_ENTRY = re.compile(r"(?P<local>[a-zA-Z0-9_$]+)(?:\s+as\s+(?P<exported>[a-zA-Z0-9_$]+))?")


def _find_exported_name(content: str, local_name: str) -> str | None:
    for block_match in PATTERN_EXPORT_BLOCK.finditer(content):
        for entry in block_match.group("entries").split(","):
            entry_match = PATTERN_EXPORT_ENTRY.fullmatch(entry.strip())
            if entry_match is not None and entry_match.group("local") == local_name:
                return entry_match.group("exported") or local_name
    return None


def find_worker_fn(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_WORKER_FN)
    if found is None:
        raise ResolveFailed("service worker wrapper not found")
    chunk_path, match = found
    wrapper_name = match.group("name")

    export_name = _find_exported_name(chunks.read(chunk_path), wrapper_name)
    if export_name is None:
        raise ResolveFailed("exported name for wrapper not found")

    return ModuleReference(export_name=export_name, module_path=chunks.url(chunk_path))


PATTERN_SEASON_NUM_ASSIGN = re.compile(r",(?P<name>[a-zA-Z0-9_$]+)=[a-zA-Z0-9_$]+.seasons.length-1")


def find_season_num(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_SEASON_NUM_ASSIGN)
    if found is None:
        raise ResolveFailed("season number assignment not found")
    chunk_path, match = found
    obj_name = match.group("name")

    export_name = _find_exported_name(chunks.read(chunk_path), obj_name)
    if export_name is None:
        raise ResolveFailed("exported name for season number not found")

    return ModuleReference(export_name=export_name, module_path=chunks.url(chunk_path))


JS_STRING = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"""
OBJECT_ASSIGN_OBJECT = re.compile(
    rf"(?:{JS_STRING})|//[^\r\n]*|/\*.*?\*/|(?P<object>\bObject\s*\.\s*assign\s*\(\s*\{{)",
    re.DOTALL,
)
OBJECT_STRING_KEY = re.compile(r"(?P<quote>['\"`])(?P<key>(?:\\.|(?!(?P=quote))[^\\\r\n])*)(?P=quote)\s*:")
PATCH_VERSION_FILENAME = re.compile(r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+)(?: - .+)?\.md\Z")


def _object_entries(content: str, opening_brace: int) -> list[str] | None:
    entries: list[str] = []
    entry_start = opening_brace + 1
    brace_depth = 1
    bracket_depth = 0
    parenthesis_depth = 0
    quote: str | None = None
    index = entry_start

    while index < len(content):
        char = content[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif content.startswith("//", index):
            newline = content.find("\n", index + 2)
            index = len(content) if newline == -1 else newline + 1
            continue
        elif content.startswith("/*", index):
            closing = content.find("*/", index + 2)
            if closing == -1:
                return None
            index = closing + 2
            continue
        elif char in "'\"`":
            quote = char
        elif char == "{":
            brace_depth += 1
        elif char == "}":
            brace_depth -= 1
            if brace_depth == 0:
                entries.append(content[entry_start:index])
                return entries
        elif char == "[":
            bracket_depth += 1
        elif char == "]":
            bracket_depth -= 1
        elif char == "(":
            parenthesis_depth += 1
        elif char == ")":
            parenthesis_depth -= 1
        elif char == "," and brace_depth == 1 and bracket_depth == 0 and parenthesis_depth == 0:
            entries.append(content[entry_start:index])
            entry_start = index + 1
        index += 1

    return None


def find_patch_version(chunks: Chunks) -> str:
    versions: list[tuple[tuple[int, int, int], str]] = []

    for _chunk_path, content in chunks.iter_contents():
        for match in OBJECT_ASSIGN_OBJECT.finditer(content):
            if match.group("object") is None:
                continue
            entries = _object_entries(content, match.end() - 1)
            if entries is None:
                continue
            for entry in entries:
                key_match = OBJECT_STRING_KEY.match(entry.lstrip())
                if key_match is None:
                    continue
                key = key_match.group("key")
                if not key.startswith("./markdown/"):
                    continue
                filename_match = PATCH_VERSION_FILENAME.fullmatch(key.rsplit("/", 1)[-1])
                if filename_match is None:
                    continue
                version = filename_match.group("version")
                major, minor, patch = map(int, version.split("."))
                versions.append(((major, minor, patch), version))

    if not versions:
        raise ResolveFailed("patch version source not found")
    return max(versions, key=lambda item: item[0])[1]
