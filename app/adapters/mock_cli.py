import mimetypes
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.adapters.base import Message, MessagingAdapter

router = APIRouter(prefix="/debug", tags=["Local mock"])


class ChatInput(BaseModel):
    sender: str = Field(default="local", min_length=1)
    text: str

    @field_validator("text")
    @classmethod
    def require_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A text message is required")
        return value


class MockAdapter(MessagingAdapter):
    """One local exchange per request, including its simulated outbound reply."""

    def __init__(self, directory: Path, upload: UploadFile | None = None):
        self.directory = directory
        self.upload = upload
        self.reply = ""

    def parse_webhook(self, payload: dict) -> list[Message]:
        if self.upload is None:
            chat = ChatInput.model_validate(payload)
            return [Message(chat.sender, "text", text=chat.text)]
        mime = (self.upload.content_type or "").split(";")[0].lower()
        if mime in ("", "application/octet-stream"):
            mime = mimetypes.guess_type(self.upload.filename or "")[0] or ""
        if mime.startswith("audio/"):
            kind = "audio"
        elif mime.startswith("image/"):
            kind = "image"
        elif mime == "application/pdf":
            kind = "document"
        else:
            raise HTTPException(415, "Expected audio, an image or a PDF")
        return [Message(payload["sender"], kind, mime_type=mime)]

    async def download_media(self, message: Message) -> Path:
        upload = self.upload
        if upload is None or not upload.size:
            raise HTTPException(422, "Expected a non-empty upload")

        def save() -> Path:
            suffix = mimetypes.guess_extension(message.mime_type) or ".bin"
            with NamedTemporaryFile(dir=self.directory, suffix=suffix, delete=False) as target:
                path = Path(target.name)
                try:
                    shutil.copyfileobj(upload.file, target)
                except OSError:
                    path.unlink(missing_ok=True)
                    raise
            return path

        return await run_in_threadpool(save)

    async def send_text(self, recipient: str, text: str) -> None:
        self.reply = text


async def exchange(request: Request, payload: dict, background: BackgroundTasks, upload: UploadFile | None = None):
    adapter = MockAdapter(request.app.state.settings.files_dir, upload)
    try:
        message, = adapter.parse_webhook(payload)
    except ValidationError:
        raise HTTPException(422, "Expected a sender and non-empty text") from None
    await request.app.state.chat.handle(adapter, message, background)
    return {"kind": message.kind, "reply": adapter.reply}


@router.post("/chat")
async def chat(request: Request, body: ChatInput, background: BackgroundTasks):
    return await exchange(request, body.model_dump(), background)


@router.post("/message")
async def debug_message(
    request: Request,
    background: BackgroundTasks,
    sender: str = Form("local", min_length=1),
    text: str = Form(""),
    file: UploadFile | None = File(None),
):
    if request.headers.get("content-type", "").partition(";")[0].lower() == "application/json":
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "Invalid JSON") from None
        return await exchange(request, payload, background)
    if file and text.strip():
        raise HTTPException(422, "Send either text or one file")
    return await exchange(request, {"sender": sender, "text": text}, background, file)


@router.post("/upload")
async def upload(request: Request, file: UploadFile, background: BackgroundTasks, sender: str = Form("local", min_length=1)):
    return await exchange(request, {"sender": sender}, background, file)
