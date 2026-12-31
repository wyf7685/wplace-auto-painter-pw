from collections.abc import Callable

import pytest

from app.exception import ResolveFailed
from app.wplace.resolver.cache import Chunks
from app.wplace.resolver.parse import find_build_version, find_map_state, find_paint_fn, find_patch_version

type MakeChunks = Callable[[str], Chunks]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('render(label, "Version: 1700000000123");', "1700000000123"),
        ("render(label, 'Version: 1.7.23'); const timestamp = 1700000000123;", None),
        ("render(label, `Version: 17000000001234`);", None),
        ("render(a, `Version: 1700000000123`); render(b, `Version: 1700000000456`);", None),
    ],
)
def test_build_version_only_accepts_an_unambiguous_layout_label(
    make_chunks: MakeChunks, source: str, expected: str | None
) -> None:
    chunks = make_chunks("const unrelated = `Version: 1700000000999`;")
    (chunks.root / "nodes").mkdir()
    (chunks.root / "nodes/0.layout.js").write_text(source, encoding="utf-8")
    assert find_build_version(chunks, {"nodes/0.layout.js", "chunks/fixture.js"}) == expected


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


def test_map_state_follows_the_initialized_instance_and_matching_teardown(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        """
        import {wrong as $more, camera as $m} from "./fixture.js";
        map.getZoom(),$more.map=map,ready();
        set(zoom,view.getZoom(),true),set(local,view),$m.map=view,ready();
        view.remove(),$m.map=null;
        """
    )
    assert find_map_state(chunks).export_name == "camera"


def test_map_state_skips_local_containers_before_an_imported_store(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        """
        import {camera as shared} from "./fixture.js";
        const local = {};
        view.getZoom(),local.map=view; local.map=null;
        next.getZoom(),shared.map=next; shared.map=null;
        """
    )
    assert find_map_state(chunks).export_name == "camera"


def test_map_state_preserves_missing_chunk_failure(make_chunks: MakeChunks) -> None:
    chunks = make_chunks(
        """
        import {state as shared} from "./missing.js";
        import {another} from "./fixture.js";
        view.getZoom(),shared.map=view; shared.map=null;
        next.getZoom(),another.map=next; another.map=null;
        """
    )
    with pytest.raises(ResolveFailed, match="import source chunk not found"):
        find_map_state(chunks)


def test_local_map_without_import_is_not_a_shared_store(make_chunks: MakeChunks) -> None:
    chunks = make_chunks("const local={}; view.getZoom(),local.map=view; local.map=null;")
    with pytest.raises(ResolveFailed, match="shared map state"):
        find_map_state(chunks)


@pytest.mark.parametrize("assignment", ["other.map=view", "store.map=other"])
def test_map_state_requires_matching_cleanup_and_camera(make_chunks: MakeChunks, assignment: str) -> None:
    chunks = make_chunks(f'import {{state as store}} from "./fixture.js"; view.getZoom(),{assignment}; store.map=null;')
    with pytest.raises(ResolveFailed, match="shared map state"):
        find_map_state(chunks)
