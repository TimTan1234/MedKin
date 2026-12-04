"""One lazy CPU Whisper model shared by all inbound adapters."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class ASRService:
    def __init__(self, model_path: str = "small", idle_seconds: float = 300):
        self.model_path = model_path
        self.idle_seconds = idle_seconds
        self._model = None
        self._lock = asyncio.Lock()
        # Native inference continues even if its awaiting request is cancelled.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        self._timer = None
        self._closed = False
        self.before_inference: Callable[[], Awaitable[None]] | None = None

    def _transcribe(self, path: Path) -> str:
        from faster_whisper import WhisperModel
        from opencc import OpenCC

        if self._model is None:
            self._model = WhisperModel(
                self.model_path, device="cpu", compute_type="int8", cpu_threads=4, num_workers=1
            )
        segments, _ = self._model.transcribe(str(path), language="zh", vad_filter=True)
        text = "".join(segment.text for segment in segments).strip()
        # The deterministic emergency rules and member aliases use simplified Chinese.
        return OpenCC("t2s").convert(text)

    def _unload(self):
        self._model = None

    async def transcribe(self, path: Path) -> str:
        async with self._lock:
            if self._closed:
                raise RuntimeError("Speech service is closed")
            if self.before_inference is not None:
                await self.before_inference()
            if self._timer is not None:
                self._timer.cancel()
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(self._executor, self._transcribe, path)
            finally:
                self._timer = loop.call_later(
                    self.idle_seconds, self._executor.submit, self._unload
                )

    @asynccontextmanager
    async def vision_slot(self):
        """Release Whisper and share its inference lock with the vision worker."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("Speech service is closed")
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            await asyncio.get_running_loop().run_in_executor(self._executor, self._unload)
            yield

    async def close(self):
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
            await asyncio.get_running_loop().run_in_executor(self._executor, self._unload)
            self._executor.shutdown()
