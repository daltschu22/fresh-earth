from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    cdse_client_id: str = ""
    cdse_client_secret: SecretStr = SecretStr("")
    data_dir: Path = Path(".data")
    geocoder_url: str = "https://nominatim.openstreetmap.org/search"
    geocoder_user_agent: str = "FreshEarth/0.1 (https://github.com/daltschu22/fresh-earth)"
    max_candidates: int = Field(24, ge=1, le=100)
    cache_max_mb: int = Field(256, ge=16, le=4096)
    search_ttl_seconds: int = Field(3600, ge=60, le=86400)

    @property
    def imagery_ready(self) -> bool:
        return bool(self.cdse_client_id and self.cdse_client_secret.get_secret_value())
