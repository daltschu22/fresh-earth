from dataclasses import dataclass
from typing import Protocol

from app.models import Quality, Scene, SearchRequest


class ProviderError(Exception):
    """Safe, user-facing error. Never include upstream response bodies or tokens."""


@dataclass
class RenderedImage:
    png: bytes
    quality: Quality
    metadata: dict


class ImageryProvider(Protocol):
    name: str

    async def search(self, request: SearchRequest, bbox: list[float]) -> list[Scene]: ...

    async def render(
        self, scene: Scene, request: SearchRequest, bbox: list[float]
    ) -> RenderedImage: ...
