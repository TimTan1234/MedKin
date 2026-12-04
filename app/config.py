from pathlib import Path
from urllib.parse import urlsplit

from pydantic import field_validator

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_path: Path = Path("data/health.db")
    files_dir: Path = Path("data/files")
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_graph_version: str = "v23.0"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    whisper_model_path: str = "small"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""

    @field_validator("ollama_base_url")
    @classmethod
    def local_ollama_only(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or url.hostname not in {"127.0.0.1", "::1", "localhost", "ollama"}
            or url.username is not None or url.path not in {"", "/"}
            or url.query or url.fragment
        ):
            raise ValueError("Use a loopback address or the local Compose Ollama service")
        return value.rstrip("/")

    @field_validator("ollama_model")
    @classmethod
    def local_model_only(cls, value: str) -> str:
        value = value.strip()
        if value.endswith("-cloud") or value.endswith(":cloud"):
            raise ValueError("Use a locally installed vision model")
        return value
