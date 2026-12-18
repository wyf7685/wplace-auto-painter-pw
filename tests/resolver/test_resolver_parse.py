from collections.abc import Callable

import pytest

from app.exception import ResolveFailed
from app.wplace.resolver.cache import Chunks
from app.wplace.resolver.parse import find_paint_fn, find_patch_version

type MakeChunks = Callable[[str], Chunks]


def test_find_patch_version_uses_markdown_map_and_numeric_order(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        """
        const releaseProse = "See ./markdown/99.99.99.md; version 99.99.99 is mentioned here.";
        const unrelated = { version: "100.0.0" };
        var renamedResult = renamedHelper(Object.entries(Object.assign({
            './markdown/1.9.9 - Earlier.md': earlierPatch,
            "./markdown/1.10.0 - Latest.md": latestPatch
        })));
        """,
    )

    assert find_patch_version(chunks) == "1.10.0"


def test_find_patch_version_accepts_declaration_start_and_single_entry_map(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        """
        var arbitraryResult = arbitraryHelper(Object.assign({
            `./markdown/1.7.5 - WPlace.md`: patchModule,
          }
        }));
        """,
    )

    assert find_patch_version(chunks) == "1.7.5"


def test_find_patch_version_ignores_quoted_map_examples(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        r"""
        const example = `Object.assign({"./markdown/99.0.0.md": prose})`;
        const patches = Object.assign({
            "./markdown/1.7.5 - \"Quoted\" title.md": patch
        });
        """,
    )

    assert find_patch_version(chunks) == "1.7.5"


@pytest.mark.parametrize(
    "source",
    [
        'const release = "version 1.7.5";',
        'const unrelated = Object.assign({"./other/1.7.5.md": patch});',
        'const malformed = Object.assign({"./markdown/1.7.md": patch});',
    ],
)
def test_find_patch_version_rejects_missing_or_malformed_sources(make_chunks: MakeChunks, source: str) -> None:
    with pytest.raises(ResolveFailed):
        find_patch_version(make_chunks(source))


def test_find_paint_fn_requires_source_chunk_on_disk(make_chunks: MakeChunks) -> None:
    chunks = make_chunks('import {painter as paintObj} from "./source.js"; await paintObj.paint([]);')

    with pytest.raises(ResolveFailed, match="import source chunk not found"):
        find_paint_fn(chunks)

    (chunks.root / "chunks" / "source.js").write_text("export const painter = {};", encoding="utf-8")
    ref = find_paint_fn(chunks)
    assert ref.export_name == "painter"
    assert ref.module_path == chunks.url("chunks/source.js")
