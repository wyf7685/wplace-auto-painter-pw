from collections.abc import Iterable

lazy import anyio
lazy import bot7685_ext.wplace
lazy import httpx2

from app.log import PerfLog, logger
lazy from app.config import GlobalConfig
lazy from app.proxy import proxy_url
lazy from app.schemas import TemplateConfig, WplacePixelCoords
lazy from app.utils import with_retry, with_semaphore

logger = logger.opt(colors=True)


def _parse_rgb_str(s: str) -> tuple[int, int, int] | None:
    if not (s := s.removeprefix("#").lower()) or len(s) != 6:
        return None

    if any(c not in "0123456789abcdef" for c in s):
        return None

    r, g, b = (int(s[i : i + 2], 16) for i in (0, 2, 4))
    return r, g, b


async def download_tiles(coords: Iterable[tuple[int, int]]) -> dict[tuple[int, int], bytes]:
    tiles: dict[tuple[int, int], bytes] = {}

    @with_semaphore(4)
    @with_retry(
        *(httpx2.ConnectError, httpx2.TimeoutException, httpx2.HTTPStatusError),
        delay=1,
    )
    async def fetch_tile(x: int, y: int) -> None:
        resp = await client.get(f"https://backend.wplace.live/files/s0/tiles/{x}/{y}.png")
        tiles[(x, y)] = resp.raise_for_status().read()

    async with (
        PerfLog.for_action("downloading tiles") as perf,
        httpx2.AsyncClient(proxy=proxy_url(GlobalConfig.load().proxy)) as client,
        anyio.create_task_group() as tg,
    ):
        for x, y in coords:
            tg.start_soon(fetch_tile, x, y)
    logger.info(f"Downloaded <g>{len(tiles)}</> tiles (<y>{perf.elapsed:.2f}</>s)")
    return tiles


@PerfLog.for_method()
async def download_preview(
    coord1: WplacePixelCoords,
    coord2: WplacePixelCoords,
    background: str | None = None,
) -> bytes:
    coord1, coord2 = coord1.fix_with(coord2)
    logger.info(f"Downloading preview from <y>{coord1.human_repr()}</> to <y>{coord2.human_repr()}</>")
    tiles = await download_tiles(coord1.all_tile_coords(coord2))

    with PerfLog.for_action("creating image") as perf:
        image = await bot7685_ext.wplace.compose_tiles(
            [*tiles.items()],
            coord1.as_tuple(),
            coord2.as_tuple(),
            _parse_rgb_str(background) if background else None,
        )
    logger.info(f"Created image in <y>{perf.elapsed:.2f}</>s")
    return image


@PerfLog.for_method()
async def calc_template_diff(
    cfg: TemplateConfig,
    *,
    include_pixels: bool = False,
) -> list[bot7685_ext.wplace.ColorEntry]:
    template_bytes = cfg.read_bytes()
    actual_bytes = await download_preview(*cfg.get_coords())

    with PerfLog.for_action("calculating template diff") as perf:
        diff = await bot7685_ext.wplace.compare(
            template_bytes,
            actual_bytes,
            include_pixels,
            template_crop=cfg.crop_area,
        )
    logger.info(f"Calculated template diff in <y>{perf.elapsed:.3f}</>s")
    logger.info(f"Template diff count: <y>{sum(e.count for e in diff)}</> pixels")

    return diff
