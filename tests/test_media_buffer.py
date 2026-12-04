import asyncio
import sys
import time
import types
from pathlib import Path

import pytest

from app.services.asr_service import ASRService
from app.services.media_buffer import MAX_EDGE, MediaBuffer


def _image(path: Path, size=(240, 180), color=(20, 100, 180)):
    from PIL import Image

    Image.new("RGB", size, color).save(path, format="JPEG")
    return path


def _pdf(path: Path, pages=2):
    import pymupdf

    document = pymupdf.open()
    for index in range(pages):
        page = document.new_page(width=2400, height=3000)
        page.insert_text((100, 100), f"page {index + 1}")
    document.save(path)
    document.close()
    return path


def test_image_debounce_batches_three_uploads_and_isolates_senders(tmp_path):
    async def exercise():
        batches = []
        delivered = asyncio.Event()

        async def on_batch(sender, pages):
            batches.append((sender, pages))
            if len(batches) == 2:
                delivered.set()

        buffer = MediaBuffer(tmp_path / "files", on_batch)
        paths = [
            _image(tmp_path / "first.jpg", color=(255, 0, 0)),
            _image(tmp_path / "second.jpg", color=(0, 255, 0)),
            _image(tmp_path / "third.jpg", color=(0, 0, 255)),
            _image(tmp_path / "other.jpg", color=(255, 255, 0)),
        ]
        started = time.monotonic()
        await buffer.add("sender-a", paths[0], "image")
        await buffer.add("sender-a", paths[1], "image")
        await buffer.add("sender-b", paths[3], "image")
        await buffer.add("sender-a", paths[2], "image")
        assert batches == []
        await asyncio.sleep(10.1)
        await asyncio.wait_for(delivered.wait(), timeout=1)
        elapsed = time.monotonic() - started
        assert elapsed >= 10
        assert len(batches) == 2
        batch_by_sender = dict(batches)
        assert set(batch_by_sender) == {"sender-a", "sender-b"}
        assert len(batch_by_sender["sender-a"]) == 3
        assert len(batch_by_sender["sender-b"]) == 1
        assert [buffer.source_for(page).read_bytes() for page in batch_by_sender["sender-a"]] == [
            path.read_bytes() for path in paths[:3]
        ]
        assert buffer.source_for(batch_by_sender["sender-b"][0]).read_bytes() == paths[3].read_bytes()
        await buffer.close()

    asyncio.run(exercise())


def test_pdf_is_rendered_to_ordered_normalized_png_pages(tmp_path):
    async def exercise():
        batches = []

        async def on_batch(sender, pages):
            batches.append((sender, pages))

        root = tmp_path / "files"
        buffer = MediaBuffer(root, on_batch, delay=10)
        source = _pdf(tmp_path / "checkup.pdf", pages=3)
        await buffer.add("member-1", source, "document")
        assert len(batches) == 1
        sender, pages = batches[0]
        assert sender == "member-1"
        assert len(pages) == 3
        from PIL import Image

        for page in pages:
            assert page.suffix == ".png"
            with Image.open(page) as image:
                assert max(image.size) <= MAX_EDGE
                assert image.format == "PNG"
        assert buffer.source_for(pages[0]).name == "source.pdf"
        assert buffer.source_for(pages[0]).read_bytes() == source.read_bytes()
        assert list(root.rglob("*.pdf"))
        await buffer.close()

    asyncio.run(exercise())


def test_media_buffer_rejects_corrupt_files_without_dispatch(tmp_path):
    async def exercise():
        batches = []

        async def on_batch(sender, pages):
            batches.append((sender, pages))

        buffer = MediaBuffer(tmp_path / "files", on_batch, delay=0)
        corrupt = tmp_path / "corrupt.jpg"
        corrupt.write_bytes(b"not an image")
        with pytest.raises(ValueError):
            await buffer.add("member", corrupt, "image")
        with pytest.raises(ValueError):
            await buffer.add("member", corrupt, "document")
        await asyncio.sleep(0)
        assert batches == []
        await buffer.close()

    asyncio.run(exercise())


def test_asr_is_lazy_serial_cpu_int8_and_unloads_after_idle(monkeypatch, tmp_path):
    calls = {"construct": [], "active": 0, "max_active": 0}

    class Segment:
        def __init__(self, text):
            self.text = text

    class StubModel:
        def __init__(self, model_path, **kwargs):
            calls["construct"].append((model_path, kwargs))

        def transcribe(self, path, **kwargs):
            calls["active"] += 1
            calls["max_active"] = max(calls["max_active"], calls["active"])
            time.sleep(0.03)
            calls["active"] -= 1
            return [Segment("  測試語音  ")], None

    class StubOpenCC:
        def __init__(self, config):
            assert config == "t2s"

        def convert(self, text):
            return text.replace("測試語音", "测试语音").strip()

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        types.SimpleNamespace(WhisperModel=StubModel),
    )
    monkeypatch.setitem(
        sys.modules,
        "opencc",
        types.SimpleNamespace(OpenCC=StubOpenCC),
    )

    async def exercise():
        service = ASRService(model_path="small", idle_seconds=0.05)
        audio = tmp_path / "audio.bin"
        audio.write_bytes(b"mock audio")
        assert service._model is None
        outputs = await asyncio.gather(
            service.transcribe(audio),
            service.transcribe(audio),
            service.transcribe(audio),
        )
        assert outputs == ["测试语音"] * 3
        assert len(calls["construct"]) == 1
        model_path, options = calls["construct"][0]
        assert model_path == "small"
        assert options["device"] == "cpu"
        assert options["compute_type"] == "int8"
        assert options["cpu_threads"] == 4
        assert calls["max_active"] == 1
        await asyncio.sleep(0.1)
        assert service._model is None
        await service.close()
        with pytest.raises(RuntimeError):
            await service.transcribe(audio)

    asyncio.run(exercise())


def test_new_image_extends_deadline_and_shutdown_flushes_once(tmp_path):
    async def exercise():
        delivered = asyncio.Event()
        batches = []

        async def on_batch(sender, pages):
            batches.append((sender, pages))
            delivered.set()

        source = _image(tmp_path / "large.jpg", size=(2100, 1100))
        buffer = MediaBuffer(tmp_path / "files", on_batch, delay=0.4)
        await buffer.add("member", source, "image")
        await asyncio.sleep(0.24)
        await buffer.add("member", source, "image")
        await asyncio.sleep(0.2)
        assert not delivered.is_set()
        await buffer.close()
        await buffer.close()
        assert len(batches) == 1
        assert len(batches[0][1]) == 2

    asyncio.run(exercise())


def test_vision_slot_unloads_whisper_and_blocks_new_transcription(monkeypatch):
    def transcribe(self, path):
        self._model = object()
        return "测试"

    monkeypatch.setattr(ASRService, "_transcribe", transcribe)

    async def exercise():
        service = ASRService()
        try:
            assert await service.transcribe(Path("test.wav")) == "测试"
            async with service.vision_slot():
                assert service._model is None
                pending = asyncio.create_task(service.transcribe(Path("test.wav")))
                await asyncio.sleep(0)
                assert not pending.done()
            assert await pending == "测试"
        finally:
            await service.close()

    asyncio.run(exercise())
