import asyncio

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.test_imagery import FakeProvider


def test_missing_credentials_and_health(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/config").json()["imagery_ready"] is False
        assert client.post("/api/search", json={"lat": 0, "lon": 0}).status_code == 503
        assert (
            client.post("/api/geocode", json={"query": "41.88, -87.63"}).json()["locations"][0][
                "lat"
            ]
            == 41.88
        )
        assert client.get("/api/images/abc.png").status_code == 404
        assert client.get("/.env").status_code == 404
        assert (
            client.post(
                "/api/geocode",
                json={"query": "0, 0"},
                headers={"Origin": "https://unrelated.example"},
            ).status_code
            == 403
        )


async def test_search_download_and_history_workflow(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=tmp_path), FakeProvider())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post("/api/search", json={"lat": 0, "lon": 0, "area_km": 0.5})
            assert response.status_code == 202
            job_id = response.json()["id"]
            await app.state.service.tasks[job_id]
            job = (await client.get(f"/api/search/{job_id}")).json()
            assert job["selected_index"] == 1
            image_id = job["acquisitions"][1]["image_id"]
            image = await client.get(f"/api/images/{image_id}.png?download=true")
            assert image.headers["content-type"] == "image/png"
            assert "attachment" in image.headers["content-disposition"]
            assert image.content.startswith(b"\x89PNG")
            metadata = (await client.get(f"/api/images/{image_id}.json")).json()
            assert metadata["quality"]["cloud_percent"] == 0
            assert metadata["bbox"] == job["bbox"]
            prior = await client.post(f"/api/search/{job_id}/acquisitions/2")
            assert prior.json()["status"] == "clear"
            assert (await client.post(f"/api/search/{job_id}/acquisitions/-1")).status_code == 404
            assert (await client.post("/api/search", json={"lat": 91, "lon": 0})).status_code == 422
            assert (
                await client.post("/api/search", json={"lat": 0, "lon": 179.999, "area_km": 20})
            ).status_code == 422


async def test_geocoder_is_cached_and_ambiguous_results_preserved(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    calls = []

    def geocoder(request):
        calls.append(request)
        assert "FreshEarth" in request.headers["User-Agent"]
        return httpx.Response(
            200,
            json=[
                {"lat": "40", "lon": "-74", "display_name": "First place"},
                {"lat": "41", "lon": "-75", "display_name": "Second place"},
            ],
        )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.MockTransport(geocoder)) as remote:
            app.state.client = remote
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                responses = await asyncio.gather(
                    *[
                        client.post("/api/geocode", json={"query": "Example place"})
                        for _ in range(3)
                    ]
                )
                assert all(len(response.json()["locations"]) == 2 for response in responses)
                assert len(calls) == 1
