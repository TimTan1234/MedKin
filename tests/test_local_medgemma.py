import asyncio
import json
import time
from pathlib import Path

import httpx
import pymupdf
import pytest

from app.db.database import connect
from app.db.repositories import CheckupRepository, MemberRepository
from app.services.asr_service import ASRService
from app.services.local_medgemma import LocalMedGemma
from app.services.media_buffer import MediaBuffer
from app.config import Settings


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send_text(self, recipient, text):
        self.sent.append((recipient, text))


def _payload(name="LDL-C", value=3.8, flag="high"):
    return {
        "report_date": "2025-06-01",
        "hospital": "社区医院",
        "items": [{
            "item_code": name,
            "item_name": "低密度脂蛋白胆固醇" if name == "LDL-C" else "空腹血糖",
            "value_num": value,
            "value_text": str(value),
            "unit": "mmol/L",
            "ref_range": "0–3.4",
            "flag": flag,
        }],
    }


def _ollama_response(content):
    return httpx.Response(200, json={"message": {"role": "assistant", "content": content}, "done": True})


def _make_settings(tmp_path):
    return Settings(
        database_path=tmp_path / "health.db",
        files_dir=tmp_path / "files",
        ollama_model="medgemma-test",
    )


def _seed(settings, phone="15550001"):
    db = connect(settings.database_path)
    try:
        member_id = MemberRepository(db).create(
            phone,
            "我",
            created_at="2025-01-01T00:00:00+08:00",
        )
        return member_id
    finally:
        db.close()


def _seed_history(settings, member_id):
    db = connect(settings.database_path)
    try:
        repo = CheckupRepository(db)
        report_id = repo.create_report(
            member_id,
            "2024-06-01",
            ["reports/2024.pdf"],
            items=[{
                "item_code": "LDL-C",
                "item_name": "低密度脂蛋白胆固醇",
                "value_num": 3.2,
                "value_text": "3.2",
                "unit": "mmol/L",
            }],
        )
        return report_id
    finally:
        db.close()


def _create_pdf(path, pages=3):
    import pymupdf

    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=1200, height=1800)
        page.insert_text((100, 100), f"Lab report page {i + 1}")
    doc.save(path)
    doc.close()
    return path


def test_three_page_pdf_stays_local_and_persists_trend_items(tmp_path):
    requests = []
    responses = [_payload("LDL-C", 3.8), _payload("GLU", 5.4), _payload("ALT", 22, "normal")]

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        return _ollama_response(json.dumps(responses[len(requests) - 1], ensure_ascii=False))

    async def exercise():
        settings = _make_settings(tmp_path)
        member_id = _seed(settings)
        _seed_history(settings, member_id)
        batch_holder = []

        async def on_batch(sender, pages):
            batch_holder.append((sender, pages))

        media = MediaBuffer(settings.files_dir, on_batch, delay=0)
        source = _create_pdf(tmp_path / "checkup.pdf", pages=3)
        await media.add("15550001", source, "document")
        sender, pages = batch_holder[0]
        assert sender == "15550001"

        asr = ASRService(idle_seconds=1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:11434") as http:
            service = LocalMedGemma(settings, http, asr)
            service.start()
            adapter = FakeAdapter()
            reply = await service.submit(
                adapter,
                sender,
                pages,
                tuple(str(media.source_for(page).relative_to(settings.files_dir.resolve())) for page in pages),
                wait=True,
            )
            await service.close()
        await media.close()
        await asr.close()
        return settings, member_id, requests, adapter, reply

    settings, member_id, requests, adapter, reply = asyncio.run(exercise())
    assert len(requests) == 3
    assert all(request.url.host == "127.0.0.1" for request in requests)
    for request in requests:
        body = json.loads(request.content)
        assert body["model"] == "medgemma-test"
        assert body["stream"] is False
        assert body["format"] == "json"
        assert body["options"]["num_ctx"] == 8192
        assert body["options"]["temperature"] == 0.1
        assert len(body["messages"][0]["images"]) == 1
    assert any("正在分析" in message for _, message in adapter.sent)
    assert reply

    db = connect(settings.database_path)
    try:
        report = db.execute(
            "SELECT * FROM checkup_reports WHERE member_id=? AND report_date='2025-06-01'",
            (member_id,),
        ).fetchone()
        assert report is not None
        assert report["status"] == "completed"
        items = db.execute(
            "SELECT item_code, value_num FROM checkup_items WHERE report_id=? ORDER BY id",
            (report["id"],),
        ).fetchall()
        assert [(row["item_code"], row["value_num"]) for row in items] == [
            ("LDL-C", 3.8),
            ("GLU", 5.4),
            ("ALT", 22.0),
        ]
        trend = CheckupRepository(db).trend(member_id, item_code="LDL-C")
        assert [row["value_num"] for row in trend] == [3.2, 3.8]
        file_paths = json.loads(report["file_paths"])
        assert len(file_paths) == 1
        assert "source" in file_paths[0]
    finally:
        db.close()


def test_invalid_page_gets_one_retry_then_skips_and_marks_partial(tmp_path):
    responses = ["not json", "{broken", json.dumps(_payload("GLU", 5.7), ensure_ascii=False)]
    request_count = 0

    def handler(request):
        nonlocal request_count
        request_count += 1
        return _ollama_response(responses.pop(0))

    async def exercise():
        settings = _make_settings(tmp_path)
        _seed(settings)
        pages = []
        from PIL import Image

        for index in range(2):
            path = settings.files_dir / f"page-{index}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (200, 100), "white").save(path)
            pages.append(path)
        (settings.files_dir / "one.pdf").write_bytes(b"original source")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            service = LocalMedGemma(settings, http, ASRService(idle_seconds=1))
            service.start()
            reply = await service.submit(
                FakeAdapter(),
                "15550001",
                tuple(pages),
                ("one.pdf",),
                wait=True,
            )
            await service.close()
        return settings, reply

    settings, reply = asyncio.run(exercise())
    assert request_count == 3  # page one retry, then page two
    assert "不完整" in reply
    db = connect(settings.database_path)
    try:
        report = db.execute("SELECT id, status FROM checkup_reports").fetchone()
        assert report["status"] == "completed"
        rows = db.execute(
            "SELECT item_code FROM checkup_items WHERE report_id=?",
            (report["id"],),
        ).fetchall()
        assert [row["item_code"] for row in rows] == ["GLU"]
    finally:
        db.close()


def test_vision_batches_serialize_and_wait_for_prior_batch(tmp_path):
    active = 0
    max_active = 0

    def handler(request):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        time.sleep(0.05)
        active -= 1
        return _ollama_response(json.dumps(_payload(), ensure_ascii=False))

    async def exercise():
        settings = _make_settings(tmp_path)
        _seed(settings)
        from PIL import Image

        image_path = settings.files_dir / "page.png"
        image_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (100, 100), "white").save(image_path)
        (settings.files_dir / "one.pdf").write_bytes(b"first source")
        (settings.files_dir / "two.pdf").write_bytes(b"second source")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            service = LocalMedGemma(settings, http, ASRService(idle_seconds=1))
            service.start()
            adapter = FakeAdapter()
            first = asyncio.create_task(service.submit(adapter, "15550001", (image_path,), ("one.pdf",), wait=True))
            second = asyncio.create_task(service.submit(adapter, "15550001", (image_path,), ("two.pdf",), wait=True))
            replies = await asyncio.gather(first, second)
            await service.close()
        return replies

    assert all(asyncio.run(exercise()))
    assert max_active == 1


def test_debug_upload_pdf_returns_local_summary(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    root = tmp_path / "files"
    database = tmp_path / "health.db"
    monkeypatch.setenv("FILES_DIR", str(root))
    monkeypatch.setenv("DATABASE_PATH", str(database))
    monkeypatch.setenv("OLLAMA_MODEL", "medgemma-test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-that-must-not-be-used")
    with pymupdf.open() as document:
        for number in range(3):
            document.new_page().insert_text((100, 100), f"Sample report, page {number + 1}")
        pdf = document.tobytes()

    with TestClient(app) as client:
        db = connect(database)
        try:
            member = MemberRepository(db).create("15550123", "测试成员")
            CheckupRepository(db).create_report(
                member, "2024-01-01", ["prior.pdf"],
                [{"item_code": "LDL-C", "item_name": "低密度脂蛋白", "value_num": 3.2,
                  "value_text": "3.2", "unit": "mmol/L"}],
            )
        finally:
            db.close()

        calls = []

        async def ollama(url, **kwargs):
            assert url == "http://127.0.0.1:11434/api/chat"
            calls.append(url)
            code = ["LDL-C", "HDL-C", "GLU"][len(calls) - 1]
            content = {
                "report_date": "2025-01-01", "hospital": "",
                "items": [
                    {"item_code": code, "item_name": code, "value_num": 3.8,
                     "value_text": "3.8", "unit": "mmol/L", "ref_range": "", "flag": "normal"}
                ],
            }
            return httpx.Response(
                200, request=httpx.Request("POST", url),
                json={"message": {"content": json.dumps(content)}},
            )

        async def forbid_cloud(*args, **kwargs):
            pytest.fail("Report processing attempted a cloud request")

        monkeypatch.setattr(app.state.medgemma._client, "post", ollama)
        monkeypatch.setattr(app.state.chat.client, "post", forbid_cloud)
        response = client.post(
            "/debug/upload", data={"sender": "15550123"},
            files={"file": ("sample.pdf", pdf, "application/pdf")},
        )
        assert response.status_code == 200
        assert len(calls) == 3
        reply = response.json()["reply"]
        assert "3.2" in reply and "3.8" in reply
        db = connect(database)
        try:
            rows = CheckupRepository(db).trend(member, item_code="LDL-C")
            assert [row["value_num"] for row in rows] == [3.2, 3.8]
            assert [row["report_date"] for row in rows] == ["2024-01-01", "2025-01-01"]
            assert len(CheckupRepository(db).list_items(rows[-1]["report_id"])) == 3
        finally:
            db.close()
