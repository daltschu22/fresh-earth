import hashlib
import json
import sqlite3
import time
from pathlib import Path

from app.models import Quality
from app.providers.base import RenderedImage


class Cache:
    """Bounded persistent image cache; never stores API credentials."""

    def __init__(self, directory: Path, max_mb: int):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "cache.sqlite3"
        self.limit = max_mb * 1024 * 1024
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS images (id TEXT PRIMARY KEY, png BLOB, metadata TEXT, touched REAL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS geocodes (query TEXT PRIMARY KEY, payload TEXT, expires REAL)"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def image_key(scene_id: str, bbox: list[float], size: int) -> str:
        return hashlib.sha256(json.dumps(["rgb-scl-v1", scene_id, bbox, size]).encode()).hexdigest()

    def get_image(self, key: str) -> RenderedImage | None:
        with self.connect() as db:
            row = db.execute("SELECT png, metadata FROM images WHERE id=?", (key,)).fetchone()
            if not row:
                return None
            db.execute("UPDATE images SET touched=? WHERE id=?", (time.time(), key))
            metadata = json.loads(row[1])
            return RenderedImage(row[0], Quality(**metadata.pop("quality")), metadata)

    def put_image(self, key: str, rendered: RenderedImage) -> None:
        metadata = {**rendered.metadata, "quality": rendered.quality.model_dump()}
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO images VALUES (?,?,?,?)",
                (key, rendered.png, json.dumps(metadata), time.time()),
            )
            total = db.execute("SELECT COALESCE(SUM(length(png)),0) FROM images").fetchone()[0]
            while total > self.limit:
                oldest = db.execute(
                    "SELECT id, length(png) FROM images ORDER BY touched LIMIT 1"
                ).fetchone()
                db.execute("DELETE FROM images WHERE id=?", (oldest[0],))
                total -= oldest[1]

    def get_geocode(self, query: str) -> list[dict] | None:
        with self.connect() as db:
            db.execute("DELETE FROM geocodes WHERE expires < ?", (time.time(),))
            row = db.execute("SELECT payload FROM geocodes WHERE query=?", (query,)).fetchone()
            return json.loads(row[0]) if row else None

    def put_geocode(self, query: str, results: list[dict]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO geocodes VALUES (?,?,?)",
                (query, json.dumps(results), time.time() + 86400 * 30),
            )
            db.execute(
                "DELETE FROM geocodes WHERE query IN (SELECT query FROM geocodes ORDER BY expires DESC LIMIT -1 OFFSET 1000)"
            )
