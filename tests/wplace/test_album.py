import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.wplace.album import AlbumConfig
from app.wplace.album.model import AlbumResponse, Player
from app.wplace.album.page import _received


def test_event_settings_do_not_replace_invalid_or_existing_data(tmp_path: Path) -> None:
    path = tmp_path / "events" / "2026-12_christmas-album" / "config.json"
    AlbumConfig.load(path)
    settings = json.loads(path.read_bytes())
    settings.update(users=["one"], trade_duplicates=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
    assert AlbumConfig.load(path).users == ["one"]
    invalid = b'{"users": [], "trade_duplicates": "false"}'
    path.write_bytes(invalid)
    with pytest.raises(ValidationError):
        AlbumConfig.load(path)
    assert path.read_bytes() == invalid


def test_keep_unplaced_copy_when_trading() -> None:
    player = Player(
        energy=0, gold=0, bar=0, clicks=1, packs=0, copies=0, placed={"bee"}, stock={"bee": 2, "deer": 2}, upgrades=[]
    )
    assert player.spare("bee") == 2
    assert player.spare("deer") == 1


def test_refill_respects_capacity_and_recharge() -> None:
    player = Player(
        energy=5,
        gold=0,
        bar=0,
        clicks=1,
        packs=0,
        copies=0,
        placed=set(),
        stock={},
        upgrades=["cell", "cell", "recharge"],
    )
    assert player.wait_seconds(200) == 125 * 50
    assert player.wait_seconds(5) > 0


@pytest.mark.parametrize(("until", "active"), [(None, True), (99, False), (100, False), (101, True)])
def test_fever_uses_server_clock(until: int | None, active: bool) -> None:
    response = AlbumResponse.model_validate(
        {
            "now": 100,
            "me": {
                "energy": 0,
                "gold": 0,
                "bar": 0,
                "clicks": 1,
                "packs": 0,
                "copies": 0,
                "placed": [],
                "stock": {},
                "upgrades": [],
                "feverUntil": until,
                "feverEnergy": 75,
            },
        }
    )
    assert response.fever is active


def test_album_loot_distinguishes_new_stickers_from_duplicates() -> None:
    before = Player(
        energy=0, gold=0, bar=0, clicks=0, packs=1, copies=0, placed={"bee"}, stock={"cactus": 1}, upgrades=[]
    )
    after = before.model_copy(update={"stock": {"cactus": 3, "bee": 1, "deer": 1}})
    assert _received(before, after) == "cactus x2, bee x1, deer x1 (new)"
    traded = after.model_copy(update={"stock": {"cactus": 1, "bee": 2, "deer": 1}})
    assert _received(after, traded) == "bee x1"
