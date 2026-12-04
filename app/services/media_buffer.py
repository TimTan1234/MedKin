"""Archive incoming checkup media and deliver ordered batches of local PNGs."""

import asyncio
import logging
import math
import shutil
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock
from typing import Any

import pymupdf
from PIL import Image, ImageOps


MAX_EDGE = 1600
_SOURCE_FILE = "source-path.txt"
_PDF_LOCK = Lock()
_logger = logging.getLogger(__name__)

Pages = tuple[Path, ...]
BatchHandler = Callable[[str, Pages], Awaitable[None]]


def _prepare_image(source: Path, directory: Path) -> Pages:
    page = directory / "image.png"
    try:
        with Image.open(source) as image:
            image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS, reducing_gap=2.0)
            ImageOps.exif_transpose(image, in_place=True)
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            with image.convert("RGBA" if has_alpha else "RGB") as output:
                output.info.clear()
                output.save(page, format="PNG")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError("The file is not a readable image") from error
    return (page,)


def _render_pdf(source: Path, directory: Path) -> Pages:
    pages = []
    with pymupdf.open(source, filetype="pdf") as document:
        if not document.is_pdf or document.needs_pass or not document.page_count:
            raise ValueError("Expected an unencrypted PDF with at least one page")
        for page in document:
            width, height = page.rect.width, page.rect.height
            if any(not math.isfinite(side) or side <= 0 for side in (width, height)):
                raise ValueError("The PDF contains a page with invalid dimensions")
            # Leave one pixel for MuPDF's outward rounding of fractional bounds.
            scale = (MAX_EDGE - 1) / max(width, height)
            matrix = pymupdf.Matrix(scale, scale)
            output = directory / f"page-{page.number + 1:06d}.png"
            page.get_pixmap(matrix=matrix, alpha=False).save(output)
            pages.append(output)
    return tuple(pages)


def _prepare_pdf(source: Path, directory: Path) -> Pages:
    # PyMuPDF uses global state and does not support concurrent calls across threads.
    with _PDF_LOCK:
        try:
            return _render_pdf(source, directory)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError("The file is not a readable, unencrypted PDF") from error
        finally:
            pymupdf.TOOLS.store_shrink(100)


def _prepare(source: Path, kind: str, root: Path) -> Pages:
    source = source.resolve()
    if not source.is_file():
        raise ValueError("The media source file does not exist")
    root.mkdir(parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix="media-", dir=root))
    try:
        if not source.is_relative_to(root):
            suffix = ".pdf" if kind == "document" else source.suffix
            archived = output / f"source{suffix}"
            shutil.copyfile(source, archived)
            source = archived
        pages = _prepare_pdf(source, output) if kind == "document" else _prepare_image(source, output)
        (output / _SOURCE_FILE).write_text(str(source.relative_to(root)), encoding="utf-8")
        return pages
    except BaseException:
        shutil.rmtree(output)
        raise


@dataclass
class _PendingImages:
    on_batch: BatchHandler
    submissions: list[tuple[float, asyncio.Future[Pages]]] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None


class MediaBuffer:
    """Debounce images per sender and deliver each PDF as a separate batch."""

    def __init__(self, files_dir: Path, on_batch: BatchHandler, delay: float = 10) -> None:
        if not math.isfinite(delay) or delay < 0:
            raise ValueError("The media debounce delay must be nonnegative and finite")
        self._root = Path(files_dir).resolve()
        self._on_batch = on_batch
        self._delay = delay
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-prepare")
        self._pending: dict[tuple[str, str], _PendingImages] = {}
        self._preparing: set[asyncio.Future[Pages]] = set()
        self._deliveries: set[asyncio.Task[None]] = set()
        self._closing: asyncio.Task[None] | None = None

    def source_for(self, page: Path) -> Path:
        """Resolve the original upload path for a prepared PNG, under files_dir."""
        page = Path(page).resolve()
        if not page.is_relative_to(self._root):
            raise ValueError("The prepared page is outside the media archive")
        relative = (page.parent / _SOURCE_FILE).read_text(encoding="utf-8")
        source = (self._root / relative).resolve()
        if not source.is_relative_to(self._root):
            raise ValueError("The source is outside the media archive")
        return source

    async def add(
        self, sender: str, path: Path, kind: str, *, channel: str = "",
        on_batch: BatchHandler | None = None,
    ) -> None:
        """Prepare a local upload, raising ValueError for invalid media."""
        if self._closing is not None:
            raise RuntimeError("The media buffer is closed")
        if not isinstance(sender, str) or not sender.strip():
            raise ValueError("A sender is required")
        if kind == "pdf":
            kind = "document"
        if kind not in ("image", "document"):
            raise ValueError("Expected an image or a PDF document")
        try:
            path = Path(path)
        except TypeError as error:
            raise ValueError("A media source path is required") from error

        async def deliver(recipient: str, pages: Pages) -> None:
            await self._on_batch(recipient, pages)
            if on_batch is not None:
                await on_batch(recipient, pages)

        loop = asyncio.get_running_loop()
        preparing = loop.run_in_executor(self._executor, _prepare, path, kind, self._root)
        self._preparing.add(preparing)
        preparing.add_done_callback(self._finish_preparation)
        if kind == "image":
            self._add_image((channel, sender), loop.time(), preparing, deliver)
            await asyncio.shield(preparing)
        else:
            await asyncio.shield(self._start_delivery(self._deliver_pdf(sender, preparing, deliver)))

    def _finish_preparation(self, future: asyncio.Future[Pages]) -> None:
        self._preparing.discard(future)
        if not future.cancelled():
            future.exception()

    def _add_image(self, key: tuple[str, str], arrived: float, preparing: asyncio.Future[Pages], deliver: BatchHandler) -> None:
        pending = self._pending.get(key)
        if pending is not None and arrived >= pending.submissions[-1][0] + self._delay:
            self._flush_images(key, pending)
            pending = None
        if pending is None:
            pending = _PendingImages(deliver)
            self._pending[key] = pending
        pending.submissions.append((arrived, preparing))
        self._schedule(key, pending)

        def remove_invalid(future: asyncio.Future[Pages]) -> None:
            if self._pending.get(key) is not pending:
                return
            if not future.cancelled() and future.exception() is None:
                return
            pending.submissions = [entry for entry in pending.submissions if entry[1] is not future]
            if pending.submissions:
                self._schedule(key, pending)
            else:
                if pending.timer is not None:
                    pending.timer.cancel()
                del self._pending[key]

        preparing.add_done_callback(remove_invalid)

    def _schedule(self, key: tuple[str, str], pending: _PendingImages) -> None:
        if pending.timer is not None:
            pending.timer.cancel()
        pending.timer = asyncio.get_running_loop().call_at(
            pending.submissions[-1][0] + self._delay, self._flush_images, key, pending
        )

    def _flush_images(self, key: tuple[str, str], pending: _PendingImages) -> None:
        if self._pending.get(key) is not pending:
            return
        if pending.timer is not None:
            pending.timer.cancel()
        del self._pending[key]
        self._start_delivery(self._deliver_images(key[1], pending))

    def _start_delivery(self, delivery: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(delivery)
        self._deliveries.add(task)

        def finished(completed: asyncio.Task[None]) -> None:
            self._deliveries.discard(completed)
            if not completed.cancelled() and (error := completed.exception()) is not None:
                _logger.warning("Media batch failed (%s)", type(error).__name__)

        task.add_done_callback(finished)
        return task

    async def _deliver_images(self, sender: str, pending: _PendingImages) -> None:
        results = await asyncio.gather(
            *(asyncio.shield(future) for _, future in pending.submissions), return_exceptions=True
        )
        pages = tuple(page for result in results if isinstance(result, tuple) for page in result)
        if pages:
            await pending.on_batch(sender, pages)

    async def _deliver_pdf(self, sender: str, preparation: asyncio.Future[Pages], deliver: BatchHandler) -> None:
        pages = await asyncio.shield(preparation)
        await deliver(sender, pages)

    async def close(self) -> None:
        """Flush pending image groups and wait for media processing to finish."""
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing)

    async def _shutdown(self) -> None:
        for sender, pending in tuple(self._pending.items()):
            self._flush_images(sender, pending)
        await asyncio.gather(*self._deliveries, *self._preparing, return_exceptions=True)
        self._executor.shutdown()
