import math
import re

from pyproj import Geod

from app.models import Location, SearchRequest

GEOD = Geod(ellps="WGS84")
COORDINATES = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*[,; ]\s*([+-]?\d+(?:\.\d+)?)\s*$")


def coordinates(query: str) -> Location | None:
    match = COORDINATES.fullmatch(query)
    if not match:
        return None
    lat, lon = map(float, match.groups())
    return Location(lat=lat, lon=lon, label=f"{lat:.5f}, {lon:.5f}")


def bounding_box(request: SearchRequest) -> list[float]:
    half = request.area_km * 500
    west, _, _ = GEOD.fwd(request.lon, request.lat, 270, half)
    east, _, _ = GEOD.fwd(request.lon, request.lat, 90, half)
    _, south, _ = GEOD.fwd(request.lon, request.lat, 180, half)
    _, north, _ = GEOD.fwd(request.lon, request.lat, 0, half)
    if west >= east:
        raise ValueError("This crop crosses the date line. Move the center or reduce the area.")
    if south < -80 or north > 84:
        raise ValueError("The crop must stay between 80° south and 84° north.")
    return [west, south, east, north]


def pixels(request: SearchRequest) -> int:
    return math.ceil(request.area_km * 1000 / 10)
