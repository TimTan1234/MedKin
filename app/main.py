import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
from fastapi import FastAPI

from app.adapters import mock_cli, whatsapp_cloud
from app.config import Settings
from app.db.database import connect
from app.services.asr_service import ASRService
from app.services.cloud_chat import CloudChat
from app.services.local_medgemma import LocalMedGemma
from app.services.media_buffer import MediaBuffer


def archive_batch(directory: Path, sender: str, pages: tuple[Path, ...]):
    """Record the completed local batch in page order for subsequent processing."""
    batches = directory / "batches"
    batches.mkdir(parents=True, exist_ok=True)
    payload = {"sender": sender, "pages": [str(p.resolve().relative_to(directory.resolve())) for p in pages]}
    with NamedTemporaryFile(dir=batches, mode="w", encoding="utf-8", delete=False) as f:
        path = Path(f.name)
        try:
            json.dump(payload, f, ensure_ascii=False)
            f.close()
            path.rename(path.with_suffix(".json"))
        finally:
            path.unlink(missing_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    connect(settings.database_path).close()
    app.state.settings = settings

    async def on_batch(sender, pages):
        await asyncio.to_thread(archive_batch, settings.files_dir, sender, pages)

    media = MediaBuffer(settings.files_dir, on_batch)
    asr = ASRService(model_path=settings.whisper_model_path)
    try:
        async with (
            httpx.AsyncClient(timeout=30) as chat_client,
            httpx.AsyncClient(timeout=180, trust_env=False, follow_redirects=False) as vision_client,
        ):
            medgemma = LocalMedGemma(settings, vision_client, asr)
            asr.before_inference = medgemma.unload_for_asr
            medgemma.start()
            app.state.medgemma = medgemma
            app.state.chat = CloudChat(settings, chat_client, asr, media, medgemma)

            async def finish_jobs():
                try:
                    await media.close()
                finally:
                    await medgemma.close()

            async with whatsapp_cloud.whatsapp_runtime(app, settings, finish_jobs):
                yield
    finally:
        await asr.close()


app = FastAPI(lifespan=lifespan)

app.include_router(mock_cli.router)
app.include_router(whatsapp_cloud.router)
