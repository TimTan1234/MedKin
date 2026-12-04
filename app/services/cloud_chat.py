"""Text-only family chat and its bounded Chat Completions tool loop."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from weakref import WeakValueDictionary

import httpx

from app.adapters.base import Message, MessagingAdapter, acknowledge
from app.config import Settings
from app.db.database import open_connection
from app.db.repositories import LOCAL_TIMEZONE, ConversationRepository, MemberRepository
from app.services.asr_service import ASRService
from app.services.media_buffer import MediaBuffer
from app.services.local_medgemma import LocalMedGemma
from app.services.guardrail import WARNING, match_emergency, record_emergency
from app.services.tools import TOOL_SCHEMAS, execute_tool

SYSTEM = """你是家庭专属的健康档案管家，通过 WhatsApp 与家人交流。语气温暖、简洁，使用口语中文。
只协助健康记录和诊前整理。绝不能下诊断、开处方或建议停药、换药。症状持续加重或不确定时，建议预约线下医生检查，并提出整理就诊记录。
有人描述不适、体征或已经发生的用药变动时，先关心对方，必要时追问一两个关键信息，调用相应工具。
区分发送人和记录归属人，代记时使用 target_member_name。结合上下文识别更正，更正原记录。
历史查询和复诊备忘录必须先调用工具，以返回的事实为准。没有记录的项目明确标明。复诊时使用标题《就诊备忘录》，列明成员、时间范围、按日期排列的症状和体征、用药、慢病及过敏史。引用更正后的数值。
工具成功才确认写入。工具提示歧义时先问清楚。仅记录用户提供的事实，不猜测症状、测量值、剂量或日期。
当前发送人及家庭称呼如下（JSON 数据）。"""


def _save_turn(db, member_id, text, reply):
    ConversationRepository(db).add_turn(member_id, text, reply)


def _save_emergency(db, phone, text, keyword, reply):
    member = MemberRepository(db).get_by_phone(phone)
    if member:
        record_emergency(db, member, text, keyword)
        _save_turn(db, member["id"], text, reply)


def _context(db, phone):
    members = MemberRepository(db)
    sender = members.get_by_phone(phone)
    if not sender:
        return None, []
    family = [{"name": m["name"], "aliases": m["aliases"]} for m in members.list_all()]
    identity = {"sender_name": sender["name"], "sender_id": sender["id"], "family": family}
    prompt = SYSTEM + json.dumps(identity, ensure_ascii=False)
    prompt += "\n当前时间：" + datetime.now(LOCAL_TIMEZONE).isoformat()
    messages = [{"role": "system", "content": prompt}]
    for row in ConversationRepository(db).recent(sender["id"], 20):
        if row["role"] in ("user", "assistant") and row["media_type"] == "text":
            if not match_emergency(row["content"]) and not row["content"].startswith("⚠️"):
                messages.append({"role": row["role"], "content": row["content"]})
    return sender["id"], messages


class CloudChat:
    def __init__(
        self, settings: Settings, client: httpx.AsyncClient, asr: ASRService,
        media: MediaBuffer, medgemma: LocalMedGemma,
    ):
        self.medgemma = medgemma
        self.asr = asr
        self.media = media
        self.settings = settings
        self.client = client
        self._locks = WeakValueDictionary()

    async def _db(self, operation, *args):
        def run():
            with closing(open_connection(self.settings.database_path)) as db:
                return operation(db, *args)
        return await asyncio.to_thread(run)

    async def handle(self, adapter: MessagingAdapter, message: Message, background=None):
        keyword = match_emergency(message.text)
        if keyword:
            reply = WARNING.format(keyword=keyword)
            try:
                await adapter.send_text(message.sender, reply)
            finally:
                args = (_save_emergency, message.sender, message.text, keyword, reply)
                if background is None:
                    await self._db(*args)
                else:
                    background.add_task(self._db, *args)
            return reply
        if message.kind != "text":
            source = await adapter.download_media(message)
            if message.kind == "audio":
                try:
                    text = await self.asr.transcribe(source)
                except Exception:
                    reply = "语音文件已保存到本地，但转写失败。请重发语音或发送文字。"
                else:
                    if text:
                        return await self.handle(adapter, Message(message.sender, "text", text=text), background)
                    reply = "未识别到清晰的人声，请重发语音或发送文字。"
            else:
                report_reply = None
                # A local PDF request can display the final answer directly.
                wait = background is not None and message.kind == "document"

                async def analyze(sender, pages):
                    nonlocal report_reply
                    root = self.settings.files_dir.resolve()
                    originals = await asyncio.to_thread(
                        lambda: tuple(dict.fromkeys(
                            str(self.media.source_for(page).relative_to(root)) for page in pages
                        ))
                    )
                    report_reply = await self.medgemma.submit(
                        adapter, sender, pages, originals, wait=wait
                    )

                try:
                    await self.media.add(
                        message.sender, source, message.kind,
                        channel=type(adapter).__name__,
                        on_batch=analyze if self.settings.ollama_model else None,
                    )
                except ValueError:
                    reply = "文件已保存到本地，但无法读取。请发送有效的图片或 PDF。"
                else:
                    if report_reply is not None:
                        return report_reply
                    if self.settings.ollama_model and message.kind == "document":
                        # The queued job owns the progress and completion notifications.
                        return ""
                    label = "图片" if message.kind == "image" else "文档"
                    reply = f"已收到你的{label}，文件已保存到本地。"
            await adapter.send_text(message.sender, reply)
            return reply

        lock = self._locks.setdefault(message.sender, asyncio.Lock())
        async with lock:
            member_id, messages = await self._db(_context, message.sender)
            if member_id is None:
                # Retain the transport receipt for unregistered senders.
                return await acknowledge(adapter, message)
            if not self.settings.openai_api_key:
                reply = "云端对话尚未配置，本次消息仅保存在本地会话记录中。"
            else:
                messages.append({"role": "user", "content": message.text})
                try:
                    reply = await self._complete(member_id, messages)
                except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                    reply = "暂时无法完成这次对话。如需确认刚才的记录，可以稍后查询。"
            await self._db(_save_turn, member_id, message.text, reply)
            await adapter.send_text(message.sender, reply)
            return reply

    async def _complete(self, member_id, messages):
        results = {}
        for round_no in range(4):
            response = await self.client.post(
                self.settings.openai_base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {self.settings.openai_api_key}"},
                json={
                    "model": self.settings.openai_model,
                    "messages": messages,
                    "tools": TOOL_SCHEMAS,
                    "tool_choice": "auto" if round_no < 3 else "none",
                },
            )
            response.raise_for_status()
            answer = response.json()["choices"][0]["message"]
            if not isinstance(answer, dict):
                raise ValueError("Invalid assistant message")
            calls = answer.get("tool_calls")
            if not calls:
                content = answer.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("Missing assistant response")
                return content.strip()
            if not isinstance(calls, list):
                raise ValueError("Invalid tool calls")
            if round_no == 3:
                break
            messages.append({"role": "assistant", "content": answer.get("content"), "tool_calls": calls})
            for call in calls:
                call_id = call["id"]
                function = call["function"]
                name = function["name"]
                try:
                    args = json.loads(function["arguments"])
                    if not isinstance(args, dict):
                        raise ValueError("工具参数必须是对象")
                    key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                    if name in {"record_symptom", "record_medication", "correct_symptom"} and key in results:
                        result = results[key]
                    else:
                        result = await self._db(execute_tool, member_id, name, args)
                        results[key] = result
                except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
                    result = {"error": str(exc) if isinstance(exc, ValueError) else "工具参数无效"}
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": json.dumps(result, ensure_ascii=False)})
        return "这次对话已达到工具调用上限。如需确认已处理的记录，可以继续查询。"
