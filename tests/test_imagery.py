import io
import json
import tarfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from app.cache import Cache
from app.config import Settings
from app.geo import bounding_box, coordinates, pixels
from app.models import Quality, Scene, SearchRequest
from app.providers.base import ProviderError, RenderedImage
from app.providers.copernicus import CopernicusProvider, quality_from_png
from app.service import SearchService


def png(color, size=50):
    output = io.BytesIO()
    Image.new("RGB", (size, size), color).save(output, format="PNG")
    return output.getvalue()


def scene(days=0):
    return Scene(id=f"scene-{days}", acquired_at=datetime.now(UTC) - timedelta(days=days))


def settings(tmp_path):
    return Settings(
        _env_file=None, data_dir=tmp_path, cdse_client_id="test", cdse_client_secret="secret"
    )


def test_coordinates_and_bounds():
    assert coordinates("37.7749, -122.4194").lat == 37.7749
    assert coordinates("Chicago") is None
    with pytest.raises(ValidationError):
        coordinates("91, 0")
    with pytest.raises(ValidationError):
        SearchRequest(lat=float("nan"), lon=0)
    with pytest.raises(ValueError, match="date line"):
        bounding_box(SearchRequest(lat=0, lon=179.999, area_km=20))
    with pytest.raises(ValueError, match="84"):
        bounding_box(SearchRequest(lat=84, lon=0, area_km=20))
    request = SearchRequest(lat=40, lon=-74, area_km=5)
    west, south, east, north = bounding_box(request)
    assert west < -74 < east and south < 40 < north
    assert pixels(request) == 500


def test_cloud_shadow_and_nodata_quality():
    image = Image.new("RGB", (10, 10), (4, 1, 0))
    values = [(8, 1, 0)] * 10 + [(9, 1, 0)] * 5 + [(10, 1, 0)] * 5
    values += [(3, 1, 0)] * 10 + [(11, 1, 0)] * 5 + [(0, 0, 0)] * 10
    values += [(1, 1, 0)] * 5 + [(4, 1, 0)] * 50
    image.putdata(values)
    output = io.BytesIO()
    image.save(output, format="PNG")
    quality = quality_from_png(output.getvalue(), 10)
    assert quality.coverage_percent == 85
    assert quality.cloud_percent == pytest.approx(100 * 20 / 85)
    assert quality.shadow_percent == pytest.approx(100 * 10 / 85)
    assert not quality.usable(SearchRequest(lat=0, lon=0, max_cloud=100))
    assert quality.usable(SearchRequest(lat=0, lon=0, max_cloud=40, min_coverage=80))


def test_empty_crop_never_qualifies_even_with_any_clouds():
    quality = quality_from_png(png((0, 0, 0)), 50)
    assert quality.coverage_percent == 0
    assert not quality.usable(SearchRequest(lat=0, lon=0, max_cloud=100))


async def test_catalog_pagination_sorting_and_overpass_dedup(tmp_path):
    newest = scene(1)
    older = scene(5)
    calls = []

    def feature(item):
        return {
            "id": item.id,
            "properties": {"datetime": item.acquired_at.isoformat(), "eo:cloud_cover": 95},
        }

    def handler(request):
        calls.append(request)
        if "openid-connect" in str(request.url):
            return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600})
        body = json.loads(request.content)
        assert request.headers["Accept"] == "application/geo+json"
        if "next" not in body:
            return httpx.Response(
                200, json={"features": [feature(older)], "context": {"next": 100}}
            )
        duplicate = newest.model_copy(
            update={
                "id": "adjacent-tile",
                "acquired_at": newest.acquired_at - timedelta(seconds=20),
            }
        )
        return httpx.Response(
            200, json={"features": [feature(duplicate), feature(newest)], "context": {}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CopernicusProvider(settings(tmp_path), client)
        request = SearchRequest(lat=0, lon=0)
        result = await provider.search(request, bounding_box(request))
        assert [s.id for s in result] == [newest.id, older.id]
        assert len(calls) == 3  # Cached token reused across pages.
        assert "filter" not in json.loads(calls[1].content)  # Cloudy tiles can contain clear crops.


async def test_process_uses_single_overpass_and_native_resolution(tmp_path):
    selected = scene(1)
    request = SearchRequest(lat=10, lon=20, area_km=0.5)
    payloads = []
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, data in {
            "image.png": png((90, 80, 60)),
            "quality.png": png((4, 1, 0)),
            "userdata.json": b'{"tiles": []}',
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    def handler(req):
        if "openid-connect" in str(req.url):
            return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600})
        payloads.append(json.loads(req.content))
        return httpx.Response(200, content=archive.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        render = await CopernicusProvider(settings(tmp_path), client).render(
            selected, request, bounding_box(request)
        )
    assert render.quality.usable(request)
    data = payloads[0]
    assert data["output"]["width"] == 50
    time_range = data["input"]["data"][0]["dataFilter"]["timeRange"]
    start = datetime.fromisoformat(time_range["from"])
    end = datetime.fromisoformat(time_range["to"])
    assert end - start == timedelta(minutes=4)
    assert start < selected.acquired_at < end
    assert data["input"]["data"][0]["processing"]["upsampling"] == "NEAREST"


class FakeProvider:
    name = "copernicus"

    def __init__(self, fail=False):
        self.scenes = [scene(i) for i in range(3)]
        self.render_calls = []
        self.fail = fail

    async def search(self, request, bbox):
        return self.scenes

    async def render(self, selected, request, bbox):
        self.render_calls.append(selected.id)
        if self.fail:
            raise ProviderError("Temporary provider failure")
        quality = Quality(
            cloud_percent=80 if selected.id == "scene-0" else 0,
            shadow_percent=0,
            coverage_percent=100,
            snow_percent=0,
        )
        return RenderedImage(png((4, 1, 0)), quality, {})


async def test_newest_clear_selected_history_and_cache(tmp_path):
    provider = FakeProvider()
    config = settings(tmp_path)
    service = SearchService(provider, Cache(tmp_path, 16), config)
    job = service.start(SearchRequest(lat=0, lon=0, area_km=0.5))
    await service.tasks[job.id]
    assert job.status == "complete"
    assert job.selected_index == 1
    assert [a.status for a in job.acquisitions] == ["rejected", "clear", "unchecked"]
    assert provider.render_calls == ["scene-0", "scene-1"]
    await service.inspect(job, 2)
    assert job.acquisitions[2].status == "clear"
    await service.inspect(job, 1)
    assert len(provider.render_calls) == 3
    # Same image can meet a different threshold without a new provider request.
    job2 = service.start(SearchRequest(lat=0, lon=0, area_km=0.5, max_cloud=100))
    await service.tasks[job2.id]
    assert job2.selected_index == 0
    assert len(provider.render_calls) == 3


async def test_provider_failure_does_not_mislabel_older_image(tmp_path):
    config = settings(tmp_path)
    provider = FakeProvider(fail=True)
    service = SearchService(provider, Cache(tmp_path, 16), config)
    job = service.start(SearchRequest(lat=0, lon=0))
    await service.tasks[job.id]
    assert job.status == "error"
    assert job.selected_index is None
    assert provider.render_calls == ["scene-0"]


async def test_bounded_checks_are_explicit(tmp_path):
    config = settings(tmp_path).model_copy(update={"max_candidates": 1})
    service = SearchService(FakeProvider(), Cache(tmp_path, 16), config)
    job = service.start(SearchRequest(lat=0, lon=0))
    await service.tasks[job.id]
    assert job.selected_index is None
    assert "newest 1 acquisitions" in job.message


async def test_auth_failure_hides_upstream_secrets(tmp_path):
    def handler(request):
        return httpx.Response(401, json={"error": "secret should not appear"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProviderError) as error:
            await CopernicusProvider(settings(tmp_path), client).token()
    assert "secret should not appear" not in str(error.value)
