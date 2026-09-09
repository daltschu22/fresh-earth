"""Bounded aerial search sessions and same-origin tile/download endpoints."""

import asyncio
import hashlib
import json
import math
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from PIL import Image
from pydantic import BaseModel, Field, model_validator

from app.geo import bounding_box
from app.models import SearchRequest
from app.providers.aerial import (
    AerialScene,
    MassGISProvider,
    NaipProvider,
    TileTransport,
    intersects,
    png_bytes,
    tile_bbox,
    world_pixel,
)
from app.providers.base import ProviderError


@dataclass
class AerialSession:
    id: str
    request: SearchRequest
    bbox: list[float]
    scenes: list[AerialScene]
    warnings: list[str]
    created: float


class AerialService:
    def __init__(self, client, cache, ttl=3600, providers=None):
        self.cache, self.ttl = cache, ttl
        transport = TileTransport(client, cache)
        self.providers = providers or {
            "naip": NaipProvider(transport),
            "massgis": MassGISProvider(transport),
        }
        self.sessions = {}
        self.searches = 0
        self.exports = asyncio.Semaphore(2)

    def prune(self):
        self.sessions = {
            key: value
            for key, value in self.sessions.items()
            if time.monotonic() - value.created < self.ttl
        }

    async def search(self, request):
        if self.searches >= 2:
            raise ProviderError("Two aerial searches are already running. Wait for one to finish.")
        bbox = bounding_box(request)
        self.searches += 1
        try:
            results = await asyncio.gather(
                *(provider.search(request, bbox) for provider in self.providers.values()),
                return_exceptions=True,
            )
        finally:
            self.searches -= 1
        scenes, warnings = [], []
        for name, result in zip(self.providers, results, strict=True):
            if isinstance(result, Exception):
                message = (
                    str(result)
                    if isinstance(result, ProviderError)
                    else "The catalog could not be read. Please retry."
                )
                warnings.append(f"{name.upper()}: {message}")
            else:
                scenes.extend(result)
        # Resolution first, newest collection end as the tie-breaker.
        scenes.sort(key=lambda scene: (scene.resolution_m, -scene.acquired_until.timestamp()))
        self.prune()
        while len(self.sessions) >= 32:
            self.sessions.pop(next(iter(self.sessions)))
        session = AerialSession(
            secrets.token_urlsafe(18), request, bbox, scenes, warnings, time.monotonic()
        )
        self.sessions[session.id] = session
        return session

    def get(self, session_id, index):
        self.prune()
        session = self.sessions.get(session_id)
        if not session:
            raise HTTPException(404, "Aerial search expired. Search this location again.")
        if not 0 <= index < len(session.scenes):
            raise HTTPException(404, "Aerial collection not found.")
        return session, session.scenes[index]

    async def tile(self, session, scene, z, x, y):
        if not scene.min_zoom <= z <= scene.max_native_zoom or not (
            0 <= x < 2**z and 0 <= y < 2**z
        ):
            raise HTTPException(422, "Invalid aerial tile coordinates.")
        bounds = tile_bbox(z, x, y)
        if not intersects(bounds, session.bbox):
            return png_bytes(Image.new("RGBA", (256, 256)))
        image = await self.providers[scene.provider].tile(scene, z, x, y)
        # Clip the edges to the searched crop, whose date metadata was checked.
        left, top = world_pixel(session.bbox[0], session.bbox[3], z)
        right, bottom = world_pixel(session.bbox[2], session.bbox[1], z)
        box = (
            max(0, math.ceil(left - x * 256)),
            max(0, math.ceil(top - y * 256)),
            min(256, math.floor(right - x * 256)),
            min(256, math.floor(bottom - y * 256)),
        )
        clipped = Image.new("RGBA", (256, 256))
        if box[2] > box[0] and box[3] > box[1]:
            clipped.paste(image.crop(box), box[:2])
        return png_bytes(clipped)

    async def export(self, session, scene, bbox):
        if (
            bbox[0] < session.bbox[0] - 1e-8
            or bbox[1] < session.bbox[1] - 1e-8
            or bbox[2] > session.bbox[2] + 1e-8
            or bbox[3] > session.bbox[3] + 1e-8
        ):
            raise HTTPException(422, "Keep the download inside the searched area.")
        key = hashlib.sha256(json.dumps(["aerial-export-v1", scene.id, bbox]).encode()).hexdigest()
        rendered = self.cache.get_image(key)
        if not rendered:
            async with self.exports:
                rendered = await self.providers[scene.provider].export(scene, bbox)
                self.cache.put_image(key, rendered)
        return {
            "image_url": f"/api/images/{key}.png?download=true",
            "metadata_url": f"/api/images/{key}.json",
            **{
                name: rendered.metadata[name]
                for name in (
                    "width",
                    "height",
                    "source_resolution_m",
                    "output_pixel_size_m_at_center",
                )
            },
        }


class DownloadView(BaseModel):
    bbox: list[float] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def valid_bbox(self):
        west, south, east, north = self.bbox
        if not all(math.isfinite(value) for value in self.bbox) or not (
            -180 <= west < east <= 180 and -80 <= south < north <= 84
        ):
            raise ValueError("Use a valid map extent within supported coordinates.")
        return self


router = APIRouter(prefix="/api/aerial")


@router.post("/search")
async def aerial_search(body: SearchRequest, request: Request):
    try:
        session = await request.app.state.aerial.search(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {
        "id": session.id,
        "bbox": session.bbox,
        "scenes": [scene.model_dump(mode="json") for scene in session.scenes],
        "warnings": session.warnings,
    }


@router.get("/{session_id}/{index}/tiles/{z}/{x}/{y}.png")
async def aerial_tile(session_id: str, index: int, z: int, x: int, y: int, request: Request):
    service = request.app.state.aerial
    session, scene = service.get(session_id, index)
    data = await service.tile(session, scene, z, x, y)
    return Response(data, media_type="image/png")


@router.post("/{session_id}/{index}/download")
async def aerial_download(session_id: str, index: int, body: DownloadView, request: Request):
    service = request.app.state.aerial
    session, scene = service.get(session_id, index)
    return await service.export(session, scene, body.bbox)
