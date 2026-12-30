import pytest

from app.schemas import WplacePixelCoords


@pytest.mark.parametrize(
    "raw",
    [
        "123, 456, 789, 12",
        "(Tl X: 123, Tl Y: 456, Px X: 789, Px Y: 12)",
        "template tlx=123 / tly=456; pixel=(789, 12)",
    ],
)
def test_parse_accepts_gui_coordinate_formats(raw: str) -> None:
    assert WplacePixelCoords.parse(raw) == WplacePixelCoords(tlx=123, tly=456, pxx=789, pxy=12)


def test_parse_share_url_uses_pixel_containing_the_point() -> None:
    url = " https://wplace.live/?lng=%2D0.0001&zoom=17.5&lat=0.0001&select=1 "
    assert WplacePixelCoords.parse(url) == WplacePixelCoords(1023, 1023, 999, 999)


@pytest.mark.parametrize(
    "coords",
    [
        WplacePixelCoords(0, 0, 0, 0),
        WplacePixelCoords(2047, 2047, 999, 999),
        WplacePixelCoords(1023, 1024, 999, 0),
        WplacePixelCoords(123, 456, 789, 12),
    ],
)
def test_share_url_round_trip(coords: WplacePixelCoords) -> None:
    assert WplacePixelCoords.parse(coords.to_share_url()) == coords


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/?lat=1.2&lng=3.4",
        "https://wplace.live/?lat=1.2&zoom=3.4",
        "https://wplace.live/?lat=&lng=3.4",
        "https://wplace.live/?lat=1&lat=2&lng=3",
        "https://wplace.live/?lat=1&lng=2&lng=",
        "https://wplace.live/?lat=NaN&lng=1",
        "https://wplace.live/?lat=0&lng=inf",
        "https://wplace.live/?lat=86&lng=0",
        "https://wplace.live/?lat=0&lng=181",
    ],
)
def test_parse_rejects_invalid_links_without_using_their_digits(url: str) -> None:
    with pytest.raises(ValueError, match="Invalid coords"):
        WplacePixelCoords.parse(url)


@pytest.mark.parametrize("raw", ["123, 456, 789", "123, 456, 789, 12, 34"])
def test_parse_requires_exactly_four_numbers(raw: str) -> None:
    with pytest.raises(ValueError, match="Invalid coords"):
        WplacePixelCoords.parse(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "2048, 2047, 999, 0",
        "2047, 2048, 999, 0",
        "2047, 2047, 1000, 0",
        "2047, 2047, 999, 1000",
        "-1, 2047, 999, 0",
        "2047, 2047, -1, 0",
    ],
)
def test_parse_rejects_out_of_range_coordinates(raw: str) -> None:
    with pytest.raises(ValueError, match="Invalid coords"):
        WplacePixelCoords.parse(raw)


def test_coordinate_offsets_remain_available_outside_config_bounds() -> None:
    coords = WplacePixelCoords(2047, 0, 999, 0).offset(1, 0)

    assert coords.as_tuple() == (2048, 0, 0, 0)
    with pytest.raises(ValueError, match="Invalid coords"):
        coords.validate_bounds()


def test_bounding_box_uses_independent_extrema_of_a_single_pass_input() -> None:
    points = [(817565, 794947), (817697, 794942), (817622, 794826), (817565, 794947)]
    start, end = WplacePixelCoords.bounding_box(WplacePixelCoords.from_abs(x, y) for x, y in points)
    assert start.to_abs() == (817565, 794826)
    assert end.to_abs() == (817697, 794947)
    assert start.size_with(end) == (133, 122)


def test_bounding_box_crosses_tiles_in_both_directions() -> None:
    points = [WplacePixelCoords(4, 5, 0, 999), WplacePixelCoords(3, 6, 999, 0)]
    start, end = WplacePixelCoords.bounding_box(points)
    assert start.as_tuple() == (3, 5, 999, 999)
    assert end.as_tuple() == (4, 6, 0, 0)
    assert start.size_with(end) == (2, 2)


def test_bounding_box_handles_single_and_empty_inputs() -> None:
    point = WplacePixelCoords(1, 2, 3, 4)
    assert WplacePixelCoords.bounding_box([point]) == (point, point)
    with pytest.raises(ValueError, match="empty"):
        WplacePixelCoords.bounding_box([])
