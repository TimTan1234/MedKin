import asyncio
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import anyio
import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse

from app.config import Settings
from app.services.cloud_chat import CloudChat
from app.services.guardrail import match_emergency

from .base import Message, MessagingAdapter


router = APIRouter()
logger = logging.getLogger(__name__)

MAX_WEBHOOK_BODY = 3 * 1024 * 1024
MEDIA_KINDS = {"audio", "image", "document"}
MEDIA_HOSTS = {"graph.facebook.com", "lookaside.fbsbx.com"}
MEDIA_SUFFIXES = {
    "application/pdf": ".pdf",
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


def _objects(value: object) -> Iterator[dict]:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def _parse_message(data: dict) -> Message | None:
    sender = data.get("from")
    kind = data.get("type")
    if not isinstance(sender, str) or not sender or not isinstance(kind, str):
        return None
    content = data.get(kind)
    if not isinstance(content, dict):
        return None
    if kind == "text":
        text = content.get("body")
        if isinstance(text, str):
            return Message(sender, kind, text=text)
    if kind in MEDIA_KINDS:
        media_id = content.get("id")
        if isinstance(media_id, str) and media_id:
            mime_type = content.get("mime_type")
            caption = content.get("caption")
            return Message(
                sender,
                kind,
                text=caption if isinstance(caption, str) else "",
                media_id=media_id,
                mime_type=mime_type if isinstance(mime_type, str) else "",
            )
    return None


class WhatsAppAdapter(MessagingAdapter):
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self._client = client
        self._graph_endpoint = f"https://graph.facebook.com/{settings.whatsapp_graph_version}"

    def parse_webhook(self, payload: dict) -> list[Message]:
        if payload.get("object", "whatsapp_business_account") != "whatsapp_business_account":
            return []
        messages = []
        phone_id = self.settings.whatsapp_phone_number_id
        for entry in _objects(payload.get("entry")):
            for change in _objects(entry.get("changes")):
                if change.get("field", "messages") != "messages":
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                metadata = value.get("metadata")
                if isinstance(metadata, dict) and phone_id:
                    incoming_phone_id = metadata.get("phone_number_id")
                    if incoming_phone_id is not None and incoming_phone_id != phone_id:
                        continue
                for data in _objects(value.get("messages")):
                    message = _parse_message(data)
                    if message is not None:
                        messages.append(message)
        return messages

    def _auth(self) -> dict[str, str]:
        if not self.settings.whatsapp_access_token:
            raise RuntimeError("WhatsApp Cloud access token is missing")
        return {"Authorization": f"Bearer {self.settings.whatsapp_access_token}"}

    async def send_text(self, recipient: str, text: str) -> None:
        phone_id = self.settings.whatsapp_phone_number_id
        if not phone_id:
            raise RuntimeError("WhatsApp Cloud phone number ID is missing")
        response = await self._client.post(
            f"{self._graph_endpoint}/{phone_id}/messages",
            headers=self._auth(),
            json={
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "text",
                "text": {"body": text},
            },
            follow_redirects=False,
        )
        response.raise_for_status()

    async def download_media(self, message: Message) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", message.media_id):
            raise ValueError("Invalid WhatsApp Cloud media ID")
        headers = self._auth()
        phone_id = self.settings.whatsapp_phone_number_id
        response = await self._client.get(
            f"{self._graph_endpoint}/{message.media_id}",
            params={"phone_number_id": phone_id} if phone_id else None,
            headers=headers,
            follow_redirects=False,
        )
        response.raise_for_status()
        metadata = response.json()
        url = httpx.URL(metadata["url"])
        if url.scheme != "https" or url.host not in MEDIA_HOSTS or url.port not in (None, 443):
            raise ValueError("Invalid WhatsApp Cloud media download host")

        mime_types = (metadata.get("mime_type"), message.mime_type)
        suffix = ".bin"
        for mime_type in mime_types:
            if isinstance(mime_type, str):
                media_type = mime_type.partition(";")[0].strip().lower()
                if media_type in MEDIA_SUFFIXES:
                    suffix = MEDIA_SUFFIXES[media_type]
                    break
        files_dir = self.settings.files_dir
        await anyio.to_thread.run_sync(lambda: files_dir.mkdir(parents=True, exist_ok=True))
        async with self._client.stream(
            "GET", url, headers=headers, follow_redirects=False
        ) as download:
            download.raise_for_status()
            file = NamedTemporaryFile(
                dir=files_dir, prefix="whatsapp-", suffix=".part", delete=False
            )
            temporary = Path(file.name)
            try:
                async with anyio.wrap_file(file) as output:
                    async for chunk in download.aiter_bytes(chunk_size=64 * 1024):
                        await output.write(chunk)
                destination = temporary.with_suffix(suffix)
                temporary.replace(destination)
                return destination
            finally:
                temporary.unlink(missing_ok=True)


async def _process_messages(
    adapter: WhatsAppAdapter,
    queue: asyncio.Queue[list[Message]],
    chat: CloudChat,
) -> None:
    while True:
        messages = await queue.get()
        try:
            for message in messages:
                try:
                    await chat.handle(adapter, message)
                except Exception as error:
                    logger.warning("WhatsApp message processing failed (%s)", type(error).__name__)
        finally:
            queue.task_done()


@asynccontextmanager
async def whatsapp_runtime(
    app: FastAPI, settings: Settings, on_drained: Callable[[], Awaitable[None]],
) -> AsyncIterator[None]:
    async with httpx.AsyncClient(timeout=20.0) as client:
        adapter = WhatsAppAdapter(settings, client)
        queue: asyncio.Queue[list[Message]] = asyncio.Queue(maxsize=128)
        app.state.whatsapp_adapter = adapter
        app.state.whatsapp_queue = queue
        # An emergency alert must be deliverable while ordinary chat awaits the cloud.
        urgent = asyncio.Queue(maxsize=128)
        app.state.whatsapp_urgent_queue = urgent
        queues = (queue, urgent)
        workers = [asyncio.create_task(_process_messages(adapter, q, app.state.chat)) for q in queues]
        try:
            yield
        finally:
            try:
                await asyncio.gather(*(q.join() for q in queues))
                await on_drained()
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)


@router.get("/webhook/whatsapp", response_class=PlainTextResponse)
async def verify_webhook(request: Request) -> str:
    params = request.query_params
    expected = request.app.state.whatsapp_adapter.settings.whatsapp_verify_token
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge")
    if (
        params.get("hub.mode") != "subscribe"
        or not challenge
        or not expected
        or not hmac.compare_digest(token.encode(), expected.encode())
    ):
        raise HTTPException(status_code=403, detail="Webhook verification failed")
    return challenge


@router.post("/webhook/whatsapp", response_class=Response)
async def receive_webhook(request: Request) -> Response:
    adapter: WhatsAppAdapter = request.app.state.whatsapp_adapter
    signature = request.headers.get("X-Hub-Signature-256", "")
    secret = adapter.settings.whatsapp_app_secret
    if not secret or not signature.startswith("sha256=") or len(signature) != 71:
        raise HTTPException(status_code=403, detail="Invalid webhook signature")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BODY:
            raise HTTPException(status_code=413, detail="Webhook payload is too large")
        body.extend(chunk)
    expected = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid webhook payload")

    messages = adapter.parse_webhook(payload)
    ordinary, urgent = [], []
    for message in messages:
        batch = urgent if match_emergency(message.text) else ordinary
        batch.append(message)
    batches = ((request.app.state.whatsapp_urgent_queue, urgent),
               (request.app.state.whatsapp_queue, ordinary))
    if any(batch and queue.full() for queue, batch in batches):
        raise HTTPException(status_code=503, detail="Webhook queue is full")
    for queue, batch in batches:
        if batch:
            queue.put_nowait(batch)
    return Response(status_code=200)
