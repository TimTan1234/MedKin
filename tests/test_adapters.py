from io import BytesIO

import hashlib
import hmac
import json
import asyncio
from threading import Event

import httpx
import pymupdf
from PIL import Image
import pytest
from fastapi.testclient import TestClient

from app.adapters.base import Message
from app.adapters.whatsapp_cloud import WhatsAppAdapter
from app.config import Settings
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "health.db"))
    monkeypatch.setenv("FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("OLLAMA_MODEL", "")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-secret")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "phone-123")
    with TestClient(app) as test_client:
        yield test_client


def test_message_contract():
    assert Message("123", "text", text="hello").sender == "123"
    assert Message("123", "audio", media_id="456").kind == "audio"


def test_debug_message_accepts_json_text(client):
    response = client.post("/debug/message", json={"sender": "15551234", "text": "hello"})
    assert response.status_code == 200
    assert response.json() == {"kind": "text", "reply": "已收到你的文字消息。"}


@pytest.mark.parametrize(
    ("content_type", "expected_kind", "reply_word"),
    [
        ("audio/ogg", "audio", "语音"),
        ("image/jpeg", "image", "图片"),
        ("application/pdf", "document", "文档"),
    ],
)
def test_debug_message_saves_supported_uploads(client, tmp_path, monkeypatch, content_type, expected_kind, reply_word):
    if expected_kind == "audio":
        async def transcribe(path):
            assert path.read_bytes() == content
            return "测试语音"

        monkeypatch.setattr(client.app.state.chat.asr, "transcribe", transcribe)
        content = b"stubbed audio"
        reply_word = "文字消息"
    elif expected_kind == "image":
        with BytesIO() as buffer:
            Image.new("RGB", (20, 30)).save(buffer, format="JPEG")
            content = buffer.getvalue()
    else:
        with pymupdf.open() as document:
            document.new_page()
            content = document.tobytes()
    response = client.post(
        "/debug/message",
        data={"sender": "15551234"},
        files={"file": ("sample", content, content_type)},
    )
    assert response.status_code == 200
    assert response.json()["kind"] == expected_kind
    assert reply_word in response.json()["reply"]
    saved_files = [path for path in (tmp_path / "files").iterdir() if path.is_file()]
    assert len(saved_files) == 1
    assert saved_files[0].read_bytes() == content


def test_debug_routes_reject_empty_text_unsupported_file_and_mixed_payload(client):
    assert client.post("/debug/message", json={"sender": "123", "text": "  "}).status_code == 422
    unsupported = client.post(
        "/debug/message",
        data={"sender": "123"},
        files={"file": ("data.txt", b"x", "text/plain")},
    )
    assert unsupported.status_code == 415
    mixed = client.post(
        "/debug/message",
        data={"sender": "123", "text": "text"},
        files={"file": ("photo.jpg", b"x", "image/jpeg")},
    )
    assert mixed.status_code == 422


def test_debug_alias_routes(client):
    chat = client.post("/debug/chat", json={"sender": "local", "text": "hi"})
    assert chat.status_code == 200
    assert chat.json()["kind"] == "text"
    with BytesIO() as buffer:
        Image.new("RGB", (20, 30), "blue").save(buffer, format="PNG")
        image = buffer.getvalue()
    upload = client.post(
        "/debug/upload",
        data={"sender": "local"},
        files={"file": ("image.png", image, "image/png")},
    )
    assert upload.status_code == 200
    assert upload.json()["kind"] == "image"


def test_whatsapp_challenge_and_signature_statuses(client, monkeypatch):
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-secret")
    # Runtime settings are captured by lifespan, so the endpoint reads its configured app state.
    client.app.state.settings.whatsapp_verify_token = "verify-secret"
    client.app.state.settings.whatsapp_phone_number_id = "phone-123"
    challenge = client.get(
        "/webhook/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "verify-secret", "hub.challenge": "12345"},
    )
    assert challenge.status_code == 200
    assert challenge.text == "12345"
    assert client.get(
        "/webhook/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
    ).status_code == 403

    payload = {"object": "whatsapp_business_account", "entry": []}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    assert client.post("/webhook/whatsapp", content=raw, headers={"content-type": "application/json"}).status_code == 403
    signature = hmac.new(b"app-secret", raw, hashlib.sha256).hexdigest()
    client.app.state.settings.whatsapp_app_secret = "app-secret"
    assert client.post(
        "/webhook/whatsapp",
        content=raw,
        headers={"content-type": "application/json", "X-Hub-Signature-256": f"sha256={signature}"},
    ).status_code == 200
    assert client.post(
        "/webhook/whatsapp",
        content=raw,
        headers={"content-type": "application/json", "X-Hub-Signature-256": "sha256=bad"},
    ).status_code == 403


def _signed_payload(payload, secret="app-secret"):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"content-type": "application/json", "X-Hub-Signature-256": f"sha256={signature}"}


def _message_payload(kind, data):
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "changes": [{
                "value": {
                    "messages": [{"from": "15551234", "type": kind, kind: data}]
                }
            }]
        }],
    }


def _metadata_payload(phone_number_id):
    payload = _message_payload("text", {"body": "Hello"})
    payload["entry"][0]["changes"][0]["value"]["metadata"] = {
        "phone_number_id": phone_number_id,
    }
    return payload


def test_whatsapp_parse_supported_message_types():
    settings = Settings(whatsapp_access_token="token")
    http = httpx.AsyncClient()
    adapter = WhatsAppAdapter(settings, http)
    parsed = adapter.parse_webhook({
        "entry": [{
            "changes": [{
                "value": {
                    "messages": [
                        {"from": "1", "type": "text", "text": {"body": "hello"}},
                        {"from": "2", "type": "audio", "audio": {"id": "123", "mime_type": "audio/ogg"}},
                        {"from": "3", "type": "image", "image": {"id": "234", "caption": "scan"}},
                        {"from": "4", "type": "document", "document": {"id": "345", "mime_type": "application/pdf"}},
                        {"from": "5", "type": "unsupported", "unsupported": {}},
                    ]
                }
            }]
        }]
    })
    assert [(message.sender, message.kind) for message in parsed] == [
        ("1", "text"), ("2", "audio"), ("3", "image"), ("4", "document")
    ]
    assert parsed[0].text == "hello"
    assert parsed[2].text == "scan"
    asyncio.run(http.aclose())


def test_signed_status_only_and_message_webhook_acknowledges_in_background(client):
    status_raw, status_headers = _signed_payload({
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}],
    })
    assert client.post("/webhook/whatsapp", content=status_raw, headers=status_headers).status_code == 200

    started = Event()
    async def record_send(recipient, text):
        started.set()

    client.app.state.whatsapp_adapter.send_text = record_send
    message_raw, message_headers = _signed_payload(_metadata_payload("phone-123"))
    response = client.post("/webhook/whatsapp", content=message_raw, headers=message_headers)
    assert response.status_code == 200
    assert response.content == b""
    assert started.wait(timeout=1), "background worker did not send a receipt"

    started.clear()
    mismatch_raw, mismatch_headers = _signed_payload(_metadata_payload("wrong-phone"))
    assert client.post(
        "/webhook/whatsapp",
        content=mismatch_raw,
        headers=mismatch_headers,
    ).status_code == 200
    assert not started.wait(timeout=0.05), "mismatched phone number ID was processed"


def test_webhook_rejects_oversized_signed_body(client):
    body = b" " * (3 * 1024 * 1024 + 1)
    signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
    response = client.post(
        "/webhook/whatsapp",
        content=body,
        headers={
            "content-type": "application/json",
            "X-Hub-Signature-256": f"sha256={signature}",
        },
    )
    assert response.status_code == 413


def test_whatsapp_meta_send_and_download_use_mocked_http(tmp_path):
    calls = []

    def handle(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"messages": [{"id": "outbound"}]})
        if request.url.path.endswith("/123"):
            return httpx.Response(
                200,
                json={
                    "url": "https://lookaside.fbsbx.com/media/test",
                    "mime_type": "image/jpeg",
                },
            )
        if request.url.path == "/media/test":
            return httpx.Response(200, content=b"image-bytes")
        return httpx.Response(404)

    async def exercise():
        settings = Settings(
            files_dir=tmp_path,
            whatsapp_access_token="access-token",
            whatsapp_phone_number_id="phone-id",
            whatsapp_graph_version="v99.0",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            adapter = WhatsAppAdapter(settings, http)
            await adapter.send_text("15551234", "reply")
            path = await adapter.download_media(
                Message("15551234", "image", media_id="123", mime_type="image/jpeg")
            )
        return path

    path = asyncio.run(exercise())
    assert path.read_bytes() == b"image-bytes"
    assert path.suffix == ".jpg"
    assert len(calls) == 3
    outbound = calls[0]
    assert outbound.url == "https://graph.facebook.com/v99.0/phone-id/messages"
    assert outbound.headers["authorization"] == "Bearer access-token"
    assert json.loads(outbound.content)["to"] == "15551234"
    assert calls[1].url.params["phone_number_id"] == "phone-id"
    assert calls[2].url.host == "lookaside.fbsbx.com"


def test_webhook_emergency_bypasses_pending_cloud_reply(client, monkeypatch):
    from contextlib import closing

    from app.db.database import connect
    from app.db.repositories import MemberRepository

    phone = "15551234"
    with closing(connect(client.app.state.settings.database_path)) as db:
        MemberRepository(db).create(phone, "测试成员")
    chatting, release, alerted = Event(), Event(), Event()

    async def delayed_completion(member_id, messages):
        chatting.set()
        await asyncio.to_thread(release.wait, 5)
        return "已收到。"

    async def capture_send(recipient, text):
        if recipient == phone and "999" in text:
            alerted.set()

    monkeypatch.setattr(client.app.state.chat, "_complete", delayed_completion)
    monkeypatch.setattr(client.app.state.settings, "openai_api_key", "local-test")
    monkeypatch.setattr(client.app.state.whatsapp_adapter, "send_text", capture_send)

    def post(text):
        raw, headers = _signed_payload(_message_payload("text", {"body": text}))
        return client.post("/webhook/whatsapp", content=raw, headers=headers)

    try:
        assert post("你好").status_code == 200
        assert chatting.wait(1)
        assert post("胸口剧烈压榨痛喘不上气").status_code == 200
        assert alerted.wait(1)
    finally:
        release.set()
