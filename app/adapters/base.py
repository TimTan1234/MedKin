from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Message:
    sender: str
    kind: str
    text: str = ""
    media_id: str = ""
    mime_type: str = ""


class MessagingAdapter(ABC):
    @abstractmethod
    def parse_webhook(self, payload: dict) -> list[Message]: ...

    @abstractmethod
    async def download_media(self, message: Message) -> Path: ...

    @abstractmethod
    async def send_text(self, recipient: str, text: str) -> None: ...


async def acknowledge(adapter: MessagingAdapter, message: Message) -> str:
    if message.kind == "text":
        reply = "已收到你的文字消息。"
    else:
        await adapter.download_media(message)
        label = {"audio": "语音", "image": "图片", "document": "文档"}[message.kind]
        reply = f"已收到你的{label}，文件已保存到本地。"
    await adapter.send_text(message.sender, reply)
    return reply
