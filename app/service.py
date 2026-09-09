import asyncio
import secrets
from datetime import UTC, datetime

from app.cache import Cache
from app.config import Settings
from app.geo import bounding_box, pixels
from app.models import Acquisition, SearchJob, SearchRequest
from app.providers.base import ImageryProvider, ProviderError


class SearchService:
    def __init__(self, provider: ImageryProvider, cache: Cache, settings: Settings):
        self.provider, self.cache, self.settings = provider, cache, settings
        self.jobs: dict[str, SearchJob] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.processing = asyncio.Semaphore(2)

    def prune(self):
        now = datetime.now(UTC)
        for key, job in list(self.jobs.items()):
            if (
                self.tasks[key].done()
                and (now - job.created_at).total_seconds() > self.settings.search_ttl_seconds
            ):
                self.jobs.pop(key)
                self.tasks.pop(key)
                self.locks.pop(key)

    def start(self, request: SearchRequest) -> SearchJob:
        self.prune()
        if sum(not task.done() for task in self.tasks.values()) >= 2:
            raise ProviderError("Two searches are already running. Wait for one to finish.")
        if len(self.jobs) >= 32:
            completed = [key for key, task in self.tasks.items() if task.done()]
            if completed:
                key = completed[0]
                self.jobs.pop(key)
                self.tasks.pop(key)
                self.locks.pop(key)
        job = SearchJob(
            id=secrets.token_urlsafe(18),
            request=request,
            bbox=bounding_box(request),
            created_at=datetime.now(UTC),
        )
        self.jobs[job.id] = job
        self.locks[job.id] = asyncio.Lock()
        self.tasks[job.id] = asyncio.create_task(self.run(job))
        return job

    async def inspect(self, job: SearchJob, index: int) -> Acquisition:
        async with self.locks[job.id]:
            item = job.acquisitions[index]
            key = self.cache.image_key(item.scene.id, job.bbox, pixels(job.request))
            rendered = self.cache.get_image(key)
            if not rendered:
                item.status = "checking"
                try:
                    async with self.processing:
                        rendered = await self.provider.render(item.scene, job.request, job.bbox)
                    rendered.metadata.update(
                        {
                            "scene": item.scene.model_dump(mode="json"),
                            "bbox": job.bbox,
                            "area_km": job.request.area_km,
                            "resolution_m": item.scene.resolution_m,
                            "attribution": "Contains modified Copernicus Sentinel data",
                        }
                    )
                    self.cache.put_image(key, rendered)
                except ProviderError as exc:
                    item.status, item.reason = "error", str(exc)
                    raise
            item.image_id = key
            item.quality = rendered.quality
            item.status = "clear" if rendered.quality.usable(job.request) else "rejected"
            if item.status == "rejected":
                item.reason = (
                    "Not enough valid data in this crop."
                    if rendered.quality.coverage_percent < job.request.min_coverage
                    else "Cloud and shadow coverage exceeds your limit."
                )
            else:
                item.reason = None
            return item

    async def run(self, job: SearchJob):
        try:
            scenes = await self.provider.search(job.request, job.bbox)
            job.acquisitions = [Acquisition(scene=scene) for scene in scenes]
            job.status = "checking"
            for index in range(min(len(scenes), self.settings.max_candidates)):
                job.message = (
                    f"Checking local cloud cover: acquisition {index + 1} of {len(scenes)}…"
                )
                item = await self.inspect(job, index)
                job.checked_count += 1
                if item.status == "clear":
                    job.selected_index = index
                    job.message = "Newest usable acquisition in your search period."
                    break
            else:
                if not scenes:
                    job.message = "No Sentinel-2 acquisitions found. Try a longer search period or another location."
                elif len(scenes) > self.settings.max_candidates:
                    job.message = f"No usable image in the newest {self.settings.max_candidates} acquisitions. Select an older date below or relax the cloud limit."
                else:
                    job.message = "No acquisition meets your cloud and coverage limits. Try a longer period or relax the cloud limit."
            job.status = "complete"
        except asyncio.CancelledError:
            job.status, job.message = "complete", "Search stopped."
            raise
        except ProviderError as exc:
            # Do not skip failed newer scenes and falsely claim an older one is newest.
            job.status, job.message = "error", str(exc)
        except Exception:
            job.status, job.message = "error", "The search could not finish. Please retry."

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
