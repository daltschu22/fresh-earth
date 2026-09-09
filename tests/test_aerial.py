import io
from datetime import UTC, datetime

import httpx
import pytest
from PIL import Image

from app.aerial import AerialService
from app.cache import Cache
from app.config import Settings
from app.main import create_app
from app.models import SearchRequest
from app.providers.aerial import (
    AerialScene,
    MassGISProvider,
    NaipProvider,
    TiledProvider,
    TileTransport,
    pixel_location,
    png_bytes,
    tile_bbox,
    world_pixel,
)
from app.providers.base import ProviderError


def feature(name, year, resolution=0.3, bbox=None):
    return {
        "id": name,
        "collection": "naip",
        "bbox": bbox or [-71.2, 42.2, -70.9, 42.5],
        "properties": {
            "datetime": f"{year}-07-07T16:00:00Z",
            "naip:year": str(year),
            "gsd": resolution,
        },
    }


def scene(provider="naip", **kwargs):
    return AerialScene(
        id=f"{provider}-test",
        source=f"{provider.upper()} test",
        provider=provider,
        acquired_at=datetime(2023, 7, 7, tzinfo=UTC),
        acquired_until=datetime(2023, 7, 7, tzinfo=UTC),
        date_note="Capture date",
        attribution="Test public imagery",
        max_native_zoom=19,
        resolution_m=0.3,
        **kwargs,
    )


async def test_naip_all_pages_resolution_ties_and_no_recent_date_filter(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        assert (
            "datetime" not in request.url.params
        )  # Existing 90-day satellite window must not hide aerial imagery.
        if "token" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "features": [feature("old", 2016, 0.5999999999999989)],
                    "links": [
                        {
                            "rel": "next",
                            "href": "https://planetarycomputer.microsoft.com/api/stac/v1/search?token=next-page",
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "features": [
                    feature("new", 2021, 0.6),
                    feature("wrong-location", 2025, 0.15, [0, 0, 1, 1]),
                ],
                "links": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cache = Cache(tmp_path, 16)
        provider = NaipProvider(TileTransport(client, cache))
        service = AerialService(client, cache, providers={"naip": provider})
        session = await service.search(SearchRequest(lat=42.36, lon=-71.06, days=30))
    assert [item.source for item in session.scenes] == ["NAIP 2021", "NAIP 2016"]
    assert len(calls) == 2
    assert all(item.resolution_m == 0.6 for item in session.scenes)


async def test_naip_pagination_failure_does_not_claim_complete_catalog(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "features": [feature("one", 2023)],
                "links": [
                    {"rel": "next", "href": "https://unexpected.example/search?token=repeated"}
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = NaipProvider(TileTransport(client, Cache(tmp_path, 16)))
        with pytest.raises(ProviderError, match="pagination"):
            await provider.search(SearchRequest(lat=42.36, lon=-71.06), [-71.1, 42.3, -71, 42.4])


async def test_massgis_checks_actual_coverage_and_marks_collection_window(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        has_coverage = request.url.params["geometry"].startswith("-71.06")
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "attributes": {
                            "TILE_NAME": "example",
                            "URL": "https://untrusted.example/download",
                        }
                    }
                ]
                if has_coverage
                else []
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MassGISProvider(TileTransport(client, Cache(tmp_path, 16)))
        result = await provider.search(
            SearchRequest(lat=42.36, lon=-71.06), [-71.1, 42.3, -71, 42.4]
        )
        assert result[0].acquired_at == datetime(2025, 3, 18, tzinfo=UTC)
        assert result[0].acquired_until == datetime(2025, 4, 23, tzinfo=UTC)
        assert "Statewide collection window" in result[0].date_note
        assert not result[0].original_downloads
        assert not await provider.search(
            SearchRequest(lat=42.8, lon=-72), [-72.1, 42.7, -71.9, 42.9]
        )
        assert not await provider.search(SearchRequest(lat=0, lon=0), [0, 0, 1, 1])
    assert len(calls) == 2


async def test_naip_tiles_lock_items_rgb_and_alpha_mosaic(tmp_path):
    calls = []
    bounds = tile_bbox(19, 158652, 194314)
    rows = [{"id": "new", "bbox": bounds}, {"id": "old", "bbox": bounds}]

    def handler(request):
        item = request.url.params["item"]
        assert request.url.params["asset_bidx"] == "image|1,2,3"
        calls.append(item)
        image = Image.new("RGBA", (256, 256), (255, 0, 0, 255))
        if item == "new":
            image = Image.new("RGBA", (256, 256))
            image.paste((0, 255, 0, 255), (0, 0, 128, 256))
        return httpx.Response(200, content=png_bytes(image))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = NaipProvider(TileTransport(client, Cache(tmp_path, 16)))
        image = await provider.tile(scene(catalog_items=rows), 19, 158652, 194314)
        assert image.getpixel((10, 10)) == (0, 255, 0, 255)
        assert image.getpixel((200, 10)) == (255, 0, 0, 255)
        await provider.tile(scene(catalog_items=rows), 19, 158652, 194314)
    assert calls == ["old", "new"]  # The second request uses the bounded persistent cache.


class FakeAerial(TiledProvider):
    name = "naip"

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    async def search(self, request, bbox):
        if self.fail:
            raise ProviderError("Catalog temporarily unavailable.")
        return [scene()]

    async def tile(self, scene, z, x, y):
        self.calls += 1
        # A repeatable pattern detects incorrect tile offsets or resizing in the export.
        image = Image.new("RGBA", (256, 256))
        image.putdata([(px, py, 100, 255) for py in range(256) for px in range(256)])
        return image


async def test_export_preserves_pixels_and_rejects_oversize_before_fetch():
    provider = FakeAerial()
    z, x, y = 19, 158652, 194314
    west, north = pixel_location(x * 256 + 20, y * 256 + 30, z)
    east, south = pixel_location(x * 256 + 120, y * 256 + 130, z)
    result = await provider.export(scene(), [west, south, east, north])
    image = Image.open(io.BytesIO(result.png))
    assert image.size[0] in (100, 101) and image.size[1] in (100, 101)
    assert image.getpixel((50, 50))[:2] in ((70, 80), (69, 80), (70, 79), (69, 79))
    assert result.quality.cloud_percent is None
    assert not result.quality.usable(SearchRequest(lat=42.36, lon=-71.06))
    assert result.metadata["crs"] == "EPSG:3857"
    assert result.metadata["source_resolution_m"] == 0.3
    calls = provider.calls
    with pytest.raises(ProviderError, match="Zoom in"):
        await provider.export(scene(), [-71.2, 42.2, -71, 42.4])
    assert provider.calls == calls


async def test_aerial_api_without_credentials_download_validation_and_expiry(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    async with app.router.lifespan_context(app):
        app.state.aerial.providers = {"naip": FakeAerial(), "massgis": FakeAerial(fail=True)}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/aerial/search", json={"lat": 42.36, "lon": -71.06, "area_km": 0.5}
            )
            assert response.status_code == 200
            body = response.json()
            assert len(body["scenes"]) == 1 and "temporarily unavailable" in body["warnings"][0]
            assert "catalog_items" not in body["scenes"][0]
            root = f"/api/aerial/{body['id']}/0"
            z = 19
            px, py = world_pixel(-71.06, 42.36, z)
            x, y = int(px // 256), int(py // 256)
            tile = await client.get(f"{root}/tiles/{z}/{x}/{y}.png")
            assert tile.status_code == 200 and tile.headers["content-type"] == "image/png"
            assert (await client.get(f"{root}/tiles/99/0/0.png")).status_code == 422
            assert (await client.get(f"{root}/tiles/19/-1/0.png")).status_code == 422
            w, n = pixel_location(x * 256 + 10, y * 256 + 10, z)
            e, s = pixel_location(x * 256 + 90, y * 256 + 90, z)
            result = await client.post(f"{root}/download", json={"bbox": [w, s, e, n]})
            assert result.status_code == 200
            image = await client.get(result.json()["image_url"])
            assert "aerial-2023" in image.headers["content-disposition"]
            metadata = (await client.get(result.json()["metadata_url"])).json()
            assert metadata["quality"]["cloud_percent"] is None
            assert metadata["scene"]["provider"] == "naip"
            assert (
                await client.post(f"{root}/download", json={"bbox": [-72, 42, -71, 43]})
            ).status_code == 422
            assert (
                await client.post(f"{root}/download", json={"bbox": [0, 0, 0, 0]})
            ).status_code == 422
            app.state.aerial.sessions[body["id"]].created -= 4000
            assert (await client.get(f"{root}/tiles/{z}/{x}/{y}.png")).status_code == 404
            for _ in range(3):
                assert (
                    await client.post(
                        "/api/aerial/search", json={"lat": 0, "lon": 179.999, "area_km": 20}
                    )
                ).status_code == 422
            assert app.state.aerial.searches == 0
