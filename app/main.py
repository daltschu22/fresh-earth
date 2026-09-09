import asyncio
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from app.aerial import AerialService
from app.aerial import router as aerial_router
from app.cache import Cache
from app.config import Settings
from app.geo import bounding_box, coordinates
from app.models import Location, SearchRequest
from app.providers.base import ProviderError
from app.providers.copernicus import CopernicusProvider
from app.service import SearchService

STATIC = Path(__file__).parent / "static"


def create_app(settings: Settings | None = None, provider=None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(90, connect=15), follow_redirects=False
        ) as client:
            app.state.client = client
            app.state.cache = Cache(settings.data_dir, settings.cache_max_mb)
            app.state.service = SearchService(
                provider or CopernicusProvider(settings, client), app.state.cache, settings
            )
            app.state.aerial = AerialService(client, app.state.cache, settings.search_ttl_seconds)
            app.state.geocode_lock = asyncio.Lock()
            app.state.last_geocode = 0.0
            yield
            await app.state.service.close()

    app = FastAPI(title="Fresh Earth", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.include_router(aerial_router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # Browser requests can only mutate this internal app from its own origin.
        origin = request.headers.get("origin")
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            and origin
            and origin != str(request.base_url).rstrip("/")
        ):
            return JSONResponse(
                {"detail": "Cross-origin requests are not allowed."}, status_code=403
            )
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://tile.openstreetmap.org; connect-src 'self'; "
            "font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/config")
    async def config():
        return {
            "imagery_ready": settings.imagery_ready or provider is not None,
            "provider": "Copernicus Data Space",
            "source": "Sentinel-2 L2A",
            "resolution_m": 10,
            "max_candidates": settings.max_candidates,
            "aerial_ready": True,
        }

    class GeocodeQuery(BaseModel):
        query: str = Field(min_length=2, max_length=300)

    @app.post("/api/geocode")
    async def geocode(body: GeocodeQuery):
        query = body.query.strip()
        try:
            location = coordinates(query)
        except ValidationError:
            raise HTTPException(
                422, "Use latitude from -80 to 84 and longitude from -180 to 180."
            ) from None
        if location:
            return {"locations": [location.model_dump()]}
        if not query:
            raise HTTPException(422, "Enter an address or latitude, longitude.")
        key = query.casefold()
        async with app.state.geocode_lock:
            results = app.state.cache.get_geocode(key)
            if results is None:
                await asyncio.sleep(max(0, 1.05 - (time.monotonic() - app.state.last_geocode)))
                try:
                    response = await app.state.client.get(
                        settings.geocoder_url,
                        params={
                            "q": query,
                            "format": "jsonv2",
                            "limit": 5,
                        },
                        headers={"User-Agent": settings.geocoder_user_agent},
                        timeout=20,
                    )
                    app.state.last_geocode = time.monotonic()
                    response.raise_for_status()
                    results = []
                    for item in response.json():
                        lat, lon = float(item["lat"]), float(item["lon"])
                        if -80 <= lat <= 84 and -180 <= lon <= 180:
                            results.append(
                                Location(
                                    lat=lat, lon=lon, label=item["display_name"][:500]
                                ).model_dump()
                            )
                    app.state.cache.put_geocode(key, results)
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    app.state.last_geocode = time.monotonic()
                    raise HTTPException(
                        502,
                        "Address search is unavailable. Enter coordinates or select a point on the map.",
                    ) from None
        return {"locations": results}

    @app.post("/api/search", status_code=202)
    async def start_search(body: SearchRequest):
        if not (settings.imagery_ready or provider):
            raise HTTPException(
                503, "Add CDSE_CLIENT_ID and CDSE_CLIENT_SECRET to connect Copernicus."
            )
        try:
            bounding_box(body)
            return app.state.service.start(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(429, str(exc)) from None

    def get_job(job_id):
        app.state.service.prune()
        job = app.state.service.jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Search expired. Run the location search again.")
        return job

    @app.get("/api/search/{job_id}")
    async def search_status(job_id: str):
        return get_job(job_id)

    @app.delete("/api/search/{job_id}", status_code=204)
    async def cancel_search(job_id: str):
        get_job(job_id)
        app.state.service.tasks[job_id].cancel()
        return Response(status_code=204)

    @app.post("/api/search/{job_id}/acquisitions/{index}")
    async def inspect_acquisition(job_id: str, index: int):
        job = get_job(job_id)
        if job.status not in ("complete", "error"):
            raise HTTPException(409, "Wait for the current search to finish.")
        if index < 0 or index >= len(job.acquisitions):
            raise HTTPException(404, "Acquisition not found.")
        item = await app.state.service.inspect(job, index)
        return item

    def get_image(image_id):
        if not re.fullmatch(r"[a-f0-9]{64}", image_id):
            raise HTTPException(404, "Image not found.")
        rendered = app.state.cache.get_image(image_id)
        if not rendered or "scene" not in rendered.metadata:
            raise HTTPException(
                404, "Image cache expired. Select the acquisition again to reload it."
            )
        return rendered

    @app.get("/api/images/{image_id}.png")
    async def image(image_id: str, download: bool = Query(False)):
        rendered = get_image(image_id)
        scene = rendered.metadata["scene"]
        date = scene["acquired_at"][:10]
        prefix = "sentinel-2" if scene["provider"] == "copernicus" else "aerial"
        headers = {
            "Content-Disposition": f'{"attachment" if download else "inline"}; filename="{prefix}-{date}-{image_id[:8]}.png"'
        }
        return Response(rendered.png, media_type="image/png", headers=headers)

    @app.get("/api/images/{image_id}.json")
    async def metadata(image_id: str):
        rendered = get_image(image_id)
        return JSONResponse(
            {**rendered.metadata, "quality": rendered.quality.model_dump()},
            headers={
                "Content-Disposition": f'attachment; filename="fresh-earth-{image_id[:8]}.json"',
            },
        )

    return app


app = create_app()
