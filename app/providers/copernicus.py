import asyncio
import io
import json
import tarfile
import time
from datetime import UTC, datetime, timedelta

import httpx
from PIL import Image

from app.config import Settings
from app.geo import pixels
from app.models import Quality, Scene, SearchRequest
from app.providers.base import ProviderError, RenderedImage

TOKEN_URL = (
    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
)
API_URL = "https://sh.dataspace.copernicus.eu"

# Both outputs use the same pixel from the same overpass. SCL stays categorical.
EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: ["B02", "B03", "B04", "SCL", "dataMask"],
    output: [
      { id: "image", bands: 4, sampleType: "UINT8" },
      { id: "quality", bands: 3, sampleType: "UINT8" }
    ],
    mosaicking: "TILE"
  };
}
function evaluatePixel(samples) {
  const s = samples.find(s => s.dataMask === 1 && s.SCL !== 0) ||
    { B02: 0, B03: 0, B04: 0, SCL: 0, dataMask: 0 };
  const color = value => Math.round(255 * Math.min(1, Math.max(0, value * 2.5)));
  return {
    image: [color(s.B04), color(s.B03), color(s.B02), 255 * s.dataMask],
    quality: [s.SCL, s.dataMask, 0]
  };
}
function updateOutputMetadata(scenes, inputMetadata, outputMetadata) {
  outputMetadata.userData = { tiles: scenes.tiles };
}
"""


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def quality_from_png(data: bytes, expected_size: int) -> Quality:
    with Image.open(io.BytesIO(data)) as image:
        if image.size != (expected_size, expected_size):
            raise ProviderError("Copernicus returned an unexpected image size.")
        rgb = image.convert("RGB")
        classes = [0] * 12
        for scl, valid, _ in rgb.get_flattened_data():
            if valid and 1 < scl < 12:
                classes[scl] += 1
        valid_pixels = sum(classes)

        def percent(count):
            return 100 * count / valid_pixels if valid_pixels else 0

        return Quality(
            cloud_percent=percent(classes[8] + classes[9] + classes[10]),
            shadow_percent=percent(classes[3]),
            snow_percent=percent(classes[11]),
            coverage_percent=100 * valid_pixels / (expected_size**2),
        )


class CopernicusProvider:
    name = "copernicus"

    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client
        self._token = ""
        self._expires = 0.0
        self._token_lock = asyncio.Lock()

    async def token(self) -> str:
        if not self.settings.imagery_ready:
            raise ProviderError(
                "Connect Copernicus credentials to search and render satellite imagery."
            )
        async with self._token_lock:
            if time.monotonic() < self._expires:
                return self._token
            try:
                response = await self.client.post(
                    TOKEN_URL,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.settings.cdse_client_id,
                        "client_secret": self.settings.cdse_client_secret.get_secret_value(),
                    },
                )
                if response.status_code in (400, 401, 403):
                    raise ProviderError(
                        "Copernicus rejected the credentials. Check the Sentinel Hub OAuth client."
                    )
                response.raise_for_status()
                payload = response.json()
                self._token = payload["access_token"]
                self._expires = time.monotonic() + max(0, int(payload["expires_in"]) - 60)
                return self._token
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                raise ProviderError(
                    "Could not authenticate with Copernicus. Try again shortly."
                ) from exc

    async def post(
        self, path: str, payload: dict, accept: str = "application/json"
    ) -> httpx.Response:
        for attempt in range(3):
            token = await self.token()
            try:
                response = await self.client.post(
                    API_URL + path,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": accept,
                    },
                )
            except httpx.HTTPError as exc:
                if attempt < 2:
                    await asyncio.sleep(attempt + 1)
                    continue
                raise ProviderError("Copernicus could not be reached. Try again shortly.") from exc
            if response.status_code == 401 and attempt < 2:
                self._expires = 0
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 2:
                    try:
                        delay = float(response.headers.get("Retry-After", attempt + 1))
                    except ValueError:
                        delay = attempt + 1
                    await asyncio.sleep(min(max(delay, 1), 10))
                    continue
                raise ProviderError(
                    "Copernicus is busy or your free quota is exhausted. Try again later."
                )
            if response.is_error:
                raise ProviderError(
                    f"Copernicus could not complete this request (HTTP {response.status_code})."
                )
            return response
        raise ProviderError("Copernicus authentication expired. Check your credentials.")

    async def search(self, request: SearchRequest, bbox: list[float]) -> list[Scene]:
        now = datetime.now(UTC)
        payload = {
            "collections": ["sentinel-2-l2a"],
            "bbox": bbox,
            "datetime": f"{iso(now - timedelta(days=request.days))}/{iso(now)}",
            "limit": 100,
        }
        # Read every page, then sort locally: catalog ordering is not assumed.
        # No aggressive tile-cloud filter: a cloudy tile can have a clear crop.
        scenes: list[Scene] = []
        seen_pages = set()
        for _ in range(20):
            response = await self.post("/catalog/v1/search", payload, "application/geo+json")
            try:
                data = response.json()
                for feature in data["features"]:
                    props = feature["properties"]
                    acquired = datetime.fromisoformat(props["datetime"].replace("Z", "+00:00"))
                    if acquired.tzinfo is None or acquired > now:
                        continue
                    cloud = props.get("eo:cloud_cover")
                    scenes.append(
                        Scene(
                            id=feature["id"],
                            acquired_at=acquired,
                            tile_cloud_percent=float(cloud) if cloud is not None else None,
                        )
                    )
                next_page = data.get("context", {}).get("next")
                if next_page is None:
                    break
                if str(next_page) in seen_pages:
                    raise ProviderError(
                        "Copernicus returned a repeated catalog page. Try a shorter date range."
                    )
                seen_pages.add(str(next_page))
                payload["next"] = next_page
            except (ValueError, KeyError, TypeError) as exc:
                raise ProviderError(
                    "Copernicus returned an unreadable acquisition catalog."
                ) from exc
        else:
            raise ProviderError("Too many acquisitions for this area. Shorten the search period.")
        scenes.sort(key=lambda scene: scene.acquired_at, reverse=True)
        # Adjacent tiles and reprocessed products from one overpass become one
        # acquisition. The ±2 minute render window stitches that overpass only.
        unique: list[Scene] = []
        for scene in scenes:
            if not unique or (unique[-1].acquired_at - scene.acquired_at).total_seconds() > 120:
                unique.append(scene)
        return unique

    async def render(
        self, scene: Scene, request: SearchRequest, bbox: list[float]
    ) -> RenderedImage:
        size = pixels(request)
        payload = {
            "input": {
                "bounds": {
                    "bbox": bbox,
                    "properties": {"crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"},
                },
                "data": [
                    {
                        "type": "sentinel-2-l2a",
                        "dataFilter": {
                            "timeRange": {
                                "from": iso(scene.acquired_at - timedelta(minutes=2)),
                                "to": iso(scene.acquired_at + timedelta(minutes=2)),
                            },
                            "mosaickingOrder": "mostRecent",
                            "maxCloudCoverage": 100,
                        },
                        "processing": {"upsampling": "NEAREST", "downsampling": "NEAREST"},
                    }
                ],
            },
            "output": {
                "width": size,
                "height": size,
                "responses": [
                    {"identifier": "image", "format": {"type": "image/png"}},
                    {"identifier": "quality", "format": {"type": "image/png"}},
                    {"identifier": "userdata", "format": {"type": "application/json"}},
                ],
            },
            "evalscript": EVALSCRIPT,
        }
        response = await self.post("/process/v1", payload, "application/tar")
        try:
            files = {}
            with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:*") as archive:
                for member in archive.getmembers():
                    name = member.name.removeprefix("./")
                    if name in ("image.png", "quality.png", "userdata.json") and member.isfile():
                        if member.size > 32 * 1024 * 1024:
                            raise ProviderError("Copernicus returned an oversized image.")
                        files[name] = archive.extractfile(member).read()
            quality = quality_from_png(files["quality.png"], size)
            with Image.open(io.BytesIO(files["image.png"])) as image:
                if image.format != "PNG" or image.size != (size, size):
                    raise ProviderError("Copernicus returned an unexpected image format.")
                image.verify()
            metadata = json.loads(files["userdata.json"])
            return RenderedImage(files["image.png"], quality, metadata)
        except (tarfile.TarError, KeyError, ValueError, OSError) as exc:
            raise ProviderError("Copernicus returned an unreadable image. Please retry.") from exc
