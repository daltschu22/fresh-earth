"""Public aerial catalogs and tiles. Upstream URLs are fixed, never browser supplied."""

import asyncio
import hashlib
import io
import json
import math
from collections import defaultdict
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
from PIL import Image
from pydantic import Field

from app.cache import Cache
from app.models import Quality, Scene, SearchRequest
from app.providers.base import ProviderError, RenderedImage

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
NAIP_TILES = "https://planetarycomputer.microsoft.com/api/data/v1/item/tiles/WebMercatorQuad"
MASS_TILES = "https://tiles1.arcgis.com/tiles/hGdibHYSPO59RG1h/arcgis/rest/services/Massachusetts_Aerial_Imagery_2025/MapServer"
MASS_INDEX = "https://services1.arcgis.com/hGdibHYSPO59RG1h/arcgis/rest/services/Color_2025_Aerial_Imagery_Index/FeatureServer/0/query"
UNKNOWN_QUALITY = Quality(
    cloud_percent=None, shadow_percent=None, coverage_percent=100, snow_percent=None
)


class AerialScene(Scene):
    acquired_until: datetime
    date_note: str
    attribution: str
    max_native_zoom: int
    min_zoom: int = 7
    catalog_items: list[dict] = Field(default_factory=list, exclude=True)
    original_downloads: list[dict] = Field(default_factory=list)


def intersects(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def world_pixel(lon, lat, zoom):
    scale = 256 * 2**zoom
    return (
        (lon + 180) / 360 * scale,
        (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * scale,
    )


def pixel_location(x, y, zoom):
    scale = 256 * 2**zoom
    return [
        x / scale * 360 - 180,
        math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / scale)))),
    ]


def tile_bbox(z, x, y):
    west, north = pixel_location(x * 256, y * 256, z)
    east, south = pixel_location((x + 1) * 256, (y + 1) * 256, z)
    return [west, south, east, north]


def detail_zoom(lat, resolution, maximum=22):
    return min(
        maximum, math.ceil(math.log2(156543.033928 * math.cos(math.radians(lat)) / resolution))
    )


def png_bytes(image):
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def decode_tile(data):
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.size != (256, 256) or image.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError
            return image.convert("RGBA")
    except (OSError, ValueError):
        raise ProviderError(
            "The aerial service returned an invalid image tile. Retry shortly."
        ) from None


class TileTransport:
    def __init__(self, client: httpx.AsyncClient, cache: Cache):
        self.client, self.cache = client, cache
        self.limit = asyncio.Semaphore(6)

    async def request(self, url, params=None, missing_ok=False):
        for attempt in range(2):
            try:
                async with self.limit:
                    response = await self.client.get(url, params=params, timeout=30)
                if missing_ok and response.status_code == 404:
                    return None
                if response.status_code in (429, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                response.raise_for_status()
                if len(response.content) > 12 * 1024 * 1024:
                    raise ProviderError(
                        "The aerial service response was too large. Reduce the area."
                    )
                return response
            except httpx.HTTPError:
                if attempt == 0:
                    continue
                raise ProviderError(
                    "The aerial service is unavailable or busy. Please retry shortly."
                ) from None

    async def json(self, url, params):
        response = await self.request(url, params)
        try:
            value = response.json()
            if not isinstance(value, dict) or "error" in value:
                raise ValueError
            return value
        except ValueError:
            raise ProviderError(
                "The aerial catalog returned an invalid response. Please retry."
            ) from None

    async def tile(self, url, params=None):
        key = hashlib.sha256(
            json.dumps(["aerial-tile-v1", url, params], sort_keys=True).encode()
        ).hexdigest()
        cached = self.cache.get_image(key)
        if cached:
            return decode_tile(cached.png)
        response = await self.request(url, params, missing_ok=True)
        image = Image.new("RGBA", (256, 256)) if response is None else decode_tile(response.content)
        self.cache.put_image(
            key, RenderedImage(png_bytes(image), UNKNOWN_QUALITY, {"kind": "aerial_tile"})
        )
        return image


class TiledProvider:
    """Extends the imagery provider's search/render contract with progressive tiles."""

    def __init__(self, transport: TileTransport):
        self.transport = transport

    async def render(
        self, scene: AerialScene, request: SearchRequest, bbox: list[float]
    ) -> RenderedImage:
        return await self.export(scene, bbox)

    async def export(self, scene: AerialScene, bbox):
        lat = (bbox[1] + bbox[3]) / 2
        z = detail_zoom(lat, scene.resolution_m, scene.max_native_zoom)
        left, top = world_pixel(bbox[0], bbox[3], z)
        right, bottom = world_pixel(bbox[2], bbox[1], z)
        left, top, right, bottom = (
            math.floor(left),
            math.floor(top),
            math.ceil(right),
            math.ceil(bottom),
        )
        width, height = right - left, bottom - top
        xs, ys = (
            range(left // 256, (right - 1) // 256 + 1),
            range(top // 256, (bottom - 1) // 256 + 1),
        )
        if width < 1 or height < 1 or max(width, height) > 4000 or len(xs) * len(ys) > 144:
            raise ProviderError(
                "Zoom in before downloading. A detailed PNG can contain up to 4,000 pixels per side."
            )
        canvas = Image.new("RGBA", (width, height))

        async def paste(x, y):
            tile = await self.tile(scene, z, x, y)
            canvas.paste(tile, (x * 256 - left, y * 256 - top))

        # Limit working memory and queued downloads as well as upstream concurrency.
        cells = [(x, y) for x in xs for y in ys]
        for start in range(0, len(cells), 6):
            await asyncio.gather(*(paste(x, y) for x, y in cells[start : start + 6]))
        histogram = canvas.getchannel("A").histogram()
        coverage = 100 * (width * height - histogram[0]) / (width * height)
        if not coverage:
            raise ProviderError(
                "This view has no imagery from the selected collection. Recenter on your location."
            )
        west, north = pixel_location(left, top, z)
        east, south = pixel_location(right, bottom, z)
        metadata = {
            "scene": scene.model_dump(mode="json"),
            "bbox": [west, south, east, north],
            "crs": "EPSG:3857",
            "bbox_crs": "EPSG:4326",
            "width": width,
            "height": height,
            "source_resolution_m": scene.resolution_m,
            "output_pixel_size_m_at_center": 156543.033928 * math.cos(math.radians(lat)) / 2**z,
            "zoom": z,
            "attribution": scene.attribution,
            "processing": "RGB web-service tiles, cropped without resizing. PNG uses Web Mercator; bbox is WGS84. Cloud coverage is not measured.",
            "source_items": scene.catalog_items,
        }
        return RenderedImage(
            png_bytes(canvas),
            UNKNOWN_QUALITY.model_copy(update={"coverage_percent": round(coverage, 2)}),
            metadata,
        )


class NaipProvider(TiledProvider):
    name = "naip"

    async def search(self, request: SearchRequest, bbox: list[float]) -> list[AerialScene]:
        if not intersects(bbox, [-125, 24, -66, 50]):
            return []
        params = {
            "collections": "naip",
            "bbox": ",".join(map(str, bbox)),
            "limit": 100,
            "sortby": "-datetime",
        }
        items = {}
        seen_tokens = set()
        for _ in range(20):
            data = await self.transport.json(STAC, params)
            if "features" not in data:
                raise ProviderError("NAIP catalog results are incomplete. Please retry.")
            for feature in data["features"]:
                # Defend against a service/proxy ignoring the spatial query.
                if feature.get("collection") == "naip" and intersects(bbox, feature["bbox"]):
                    items[feature["id"]] = feature
            next_link = next(
                (link for link in data.get("links", []) if link.get("rel") == "next"), None
            )
            if not next_link:
                break
            token = parse_qs(urlparse(next_link["href"]).query).get("token", [None])[0]
            if not token or token in seen_tokens:
                raise ProviderError(
                    "NAIP catalog pagination could not finish. Reduce the search area."
                )
            seen_tokens.add(token)
            params = {**params, "token": token}
        else:
            raise ProviderError("This area has too many aerial records. Reduce the search area.")
        groups = defaultdict(list)
        for item in items.values():
            properties = item["properties"]
            acquired = datetime.fromisoformat(properties["datetime"].replace("Z", "+00:00"))
            resolution = round(float(properties["gsd"]), 6)
            if not math.isfinite(resolution) or not 0.05 <= resolution <= 10:
                raise ProviderError("NAIP returned invalid resolution metadata.")
            groups[str(properties["naip:year"])].append(
                {
                    "id": item["id"],
                    "bbox": item["bbox"],
                    "acquired_at": acquired.isoformat(),
                    "resolution_m": resolution,
                }
            )
        scenes = []
        for year, records in groups.items():
            if not any(
                row["bbox"][0] <= request.lon <= row["bbox"][2]
                and row["bbox"][1] <= request.lat <= row["bbox"][3]
                for row in records
            ):
                continue
            records.sort(key=lambda row: (row["acquired_at"], row["id"]), reverse=True)
            dates = [datetime.fromisoformat(row["acquired_at"]) for row in records]
            resolution = max(row["resolution_m"] for row in records)
            digest = hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()[:16]
            scenes.append(
                AerialScene(
                    id=f"naip-{year}-{digest}",
                    acquired_at=min(dates),
                    acquired_until=max(dates),
                    source=f"NAIP {year}",
                    provider=self.name,
                    resolution_m=resolution,
                    date_note="Capture date range of the source tiles intersecting your search area. This archive may lag the newest USDA releases.",
                    attribution="USDA NAIP · Hosted by Microsoft Planetary Computer",
                    max_native_zoom=detail_zoom(request.lat, resolution),
                    catalog_items=records,
                )
            )
        return scenes

    async def tile(self, scene, z, x, y):
        bbox = tile_bbox(z, x, y)
        canvas = Image.new("RGBA", (256, 256))
        # Newest pixels win within this acquisition year; never mix years.
        for item in reversed(scene.catalog_items):
            if intersects(bbox, item["bbox"]):
                tile = await self.transport.tile(
                    f"{NAIP_TILES}/{z}/{x}/{y}@1x",
                    {
                        "collection": "naip",
                        "item": item["id"],
                        "assets": "image",
                        "asset_bidx": "image|1,2,3",
                        "format": "png",
                    },
                )
                canvas.alpha_composite(tile)
        return canvas


class MassGISProvider(TiledProvider):
    name = "massgis"

    async def search(self, request: SearchRequest, bbox: list[float]) -> list[AerialScene]:
        if not intersects(bbox, [-73.6, 41.2, -69.8, 42.95]):
            return []
        data = await self.transport.json(
            MASS_INDEX,
            {
                "f": "json",
                "where": "1=1",
                "geometry": f"{request.lon},{request.lat}",
                "geometryType": "esriGeometryPoint",
                "inSR": 4326,
                "spatialRel": "esriSpatialRelIntersects",
                "outFields": "TILE_NAME,URL",
                "returnGeometry": "false",
            },
        )
        if "features" not in data:
            raise ProviderError("MassGIS coverage could not be checked. Please retry.")
        if not data["features"]:
            return []
        downloads = []
        for feature in data["features"]:
            row = feature["attributes"]
            url = row.get("URL", "")
            if url.startswith(
                "https://s3.dualstack.us-east-1.amazonaws.com/download.massgis.digital.mass.gov/images/coq2025_jp2/"
            ):
                downloads.append({"name": row["TILE_NAME"], "url": url})
        return [
            AerialScene(
                id="massgis-2025",
                acquired_at=datetime(2025, 3, 18, tzinfo=UTC),
                acquired_until=datetime(2025, 4, 23, tzinfo=UTC),
                source="MassGIS 2025",
                provider=self.name,
                resolution_m=0.15,
                date_note="Statewide collection window, March 18–April 23, 2025. The tile layer does not publish the exact capture day for this location. Cape Cod originals have 7.5 cm pixels; this web view is limited to the published tile levels.",
                attribution="MassGIS · Commonwealth of Massachusetts",
                max_native_zoom=20,
                original_downloads=downloads,
            )
        ]

    async def tile(self, scene, z, x, y):
        return await self.transport.tile(f"{MASS_TILES}/tile/{z}/{y}/{x}", {"blankTile": "false"})
