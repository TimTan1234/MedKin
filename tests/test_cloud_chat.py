import json
from io import BytesIO
from datetime import datetime, timedelta

import httpx
import pytest
from PIL import Image
from fastapi.testclient import TestClient

from app.db.database import connect
from app.db.repositories import LOCAL_TIMEZONE, MemberRepository
from app.main import app


@pytest.fixture
def chat_client(tmp_path, monkeypatch):
    database_path = tmp_path / "health.db"
    monkeypatch.setenv("DATABASE_PATH", str(database_path))
    monkeypatch.setenv("FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("OLLAMA_MODEL", "")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    with TestClient(app) as test_client:
        db = connect(database_path)
        members = MemberRepository(db)
        created_at = datetime.now(LOCAL_TIMEZONE).isoformat()
        sender_id = members.create("15550001", "我", aliases=["自己"], created_at=created_at)
        mom_id = members.create(
            "15550002",
            "妈妈",
            aliases=["我妈", "老妈"],
            chronic_conditions=["高血压"],
            allergies=["青霉素"],
            created_at=created_at,
        )
        db.close()
        yield test_client, sender_id, mom_id, database_path


def _completion(message, *, tool_calls=None):
    assistant = {"role": "assistant", "content": message}
    if tool_calls is not None:
        assistant["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={"choices": [{"index": 0, "message": assistant, "finish_reason": "tool_calls" if tool_calls else "stop"}]},
    )


def _call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _install_transport(test_client, handler):
    test_client.app.state.chat.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=2,
    )


def _db_rows(database_path, query, params=()):
    db = connect(database_path)
    try:
        return db.execute(query, params).fetchall()
    finally:
        db.close()


def test_emergency_bypasses_cloud_and_is_saved_as_severe(chat_client):
    client, sender_id, mom_id, database_path = chat_client
    requests = []

    def handler(request):
        requests.append(request)
        return _completion("should never be called")

    _install_transport(client, handler)
    response = client.post(
        "/debug/message",
        json={"sender": "15550001", "text": "我妈胸口剧烈压榨痛喘不上气"},
    )
    assert response.status_code == 200
    assert response.json()["kind"] == "text"
    assert "急诊" in response.json()["reply"]
    assert requests == []

    records = _db_rows(
        database_path,
        "SELECT member_id, reported_by, severity, symptoms, raw_summary FROM symptom_logs",
    )
    assert len(records) == 1
    assert records[0]["member_id"] == mom_id
    assert records[0]["reported_by"] == sender_id
    assert records[0]["severity"] == "severe"
    assert "胸口" in records[0]["raw_summary"]


def test_symptom_record_correction_and_visit_memo_use_real_tools(chat_client):
    client, sender_id, mom_id, database_path = chat_client
    request_bodies = []
    scripted = [
        _completion(
            "",
            tool_calls=[_call("record-1", "record_symptom", {
                "target_member_name": "我妈",
                "symptoms": ["失眠"],
                "raw_summary": "妈妈昨晚没睡好，早上血压148/92",
                "metrics": {"bp": "148/92"},
                "occurred_at": (datetime.now(LOCAL_TIMEZONE) - timedelta(days=1)).isoformat(),
            })],
        ),
        _completion("已帮妈妈记录睡眠和血压。"),
        _completion(
            "",
            tool_calls=[_call("correct-1", "correct_symptom", {
                "metrics": {"bp": "138/88"},
                "raw_summary": "更正血压为138/88",
            })],
        ),
        _completion("已更正血压记录。"),
        _completion(
            "",
            tool_calls=[_call("memo-1", "visit_memo", {
                "target_member_name": "妈妈",
                "days": 30,
            })],
        ),
    ]

    def handler(request):
        body = json.loads(request.content)
        request_bodies.append(body)
        assert request.headers["authorization"] == "Bearer test-key"
        if not scripted:
            tool_result = next(
                message["content"]
                for message in reversed(body["messages"])
                if message.get("role") == "tool"
            )
            assert "138/88" in tool_result
            return _completion("已整理近一个月记录：血压更正为 138/88。")
        return scripted.pop(0)

    _install_transport(client, handler)
    first = client.post(
        "/debug/message",
        json={"sender": "15550001", "text": "我妈昨晚没睡好，早上测血压148/92"},
    )
    assert first.status_code == 200
    corrected = client.post(
        "/debug/message",
        json={"sender": "15550001", "text": "记错了是138/88"},
    )
    assert corrected.status_code == 200
    memo = client.post(
        "/debug/message",
        json={"sender": "15550001", "text": "整理一下我妈最近30天记录准备复诊"},
    )
    assert memo.status_code == 200
    assert "138/88" in memo.json()["reply"]

    logs = _db_rows(
        database_path,
        "SELECT member_id, reported_by, symptoms, metrics, raw_summary FROM symptom_logs",
    )
    assert len(logs) == 1
    assert logs[0]["member_id"] == mom_id
    assert logs[0]["reported_by"] == sender_id
    assert json.loads(logs[0]["symptoms"]) == ["失眠"]
    assert json.loads(logs[0]["metrics"]) == {"bp": "138/88"}

    tool_names = [
        call["function"]["name"]
        for body in request_bodies
        for call in body.get("messages", [])
        if call.get("role") == "assistant"
        for call in call.get("tool_calls", [])
    ]
    assert tool_names == ["record_symptom", "correct_symptom", "visit_memo"]
    memo_tool_output = next(
        message["content"]
        for body in request_bodies
        for message in body["messages"]
        if message.get("role") == "tool" and "高血压" in message["content"]
    )
    assert "138/88" in memo_tool_output
    conversation = _db_rows(database_path, "SELECT member_id, role, content FROM conversations ORDER BY id")
    assert [row["role"] for row in conversation] == ["user", "assistant"] * 3
    assert {row["member_id"] for row in conversation} == {sender_id}
    assert [row["content"] for row in conversation[1::2]] == [
        response.json()["reply"] for response in (first, corrected, memo)
    ]


def test_tool_loop_is_bounded_to_three_calls_and_recent_history_is_sent(chat_client):
    client, sender_id, _, database_path = chat_client
    db = connect(database_path)
    now = datetime.now(LOCAL_TIMEZONE)
    for index in range(25):
        db.execute(
            "INSERT INTO conversations(member_id, role, content, created_at) VALUES(?, ?, ?, ?)",
            (sender_id, "user", f"older-{index}", (now - timedelta(minutes=25 - index)).isoformat()),
        )
    db.commit()
    db.close()

    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        next_call = len(requests)
        if next_call <= 3:
            return _completion(
                "",
                tool_calls=[_call(f"loop-{next_call}", "query_records", {"days": 1})],
            )
        return _completion(
            "",
            tool_calls=[_call("loop-4", "query_records", {"days": 1})],
        )

    _install_transport(client, handler)
    response = client.post(
        "/debug/message",
        json={"sender": "15550001", "text": "请帮我持续查询直到全部完成"},
    )
    assert response.status_code == 200
    assert len(requests) == 4
    assert [body["tool_choice"] for body in requests] == ["auto", "auto", "auto", "none"]
    sent_user_history = [
        message["content"]
        for message in requests[0]["messages"]
        if message["role"] == "user"
    ]
    assert "older-24" in sent_user_history
    assert "older-0" not in sent_user_history
    assert "工具调用上限" in response.json()["reply"]


def test_unknown_sender_and_media_never_call_cloud_or_leak_upload(chat_client):
    client, _, _, _ = chat_client
    requests = []

    def handler(request):
        requests.append(request)
        return _completion("unexpected")

    _install_transport(client, handler)
    unknown = client.post(
        "/debug/message",
        json={"sender": "15559999", "text": "hello"},
    )
    assert unknown.status_code == 200
    with BytesIO() as buffer:
        Image.new("RGB", (20, 30)).save(buffer, format="JPEG")
        contents = buffer.getvalue()
    image = client.post(
        "/debug/message",
        data={"sender": "15550001"},
        files={"file": ("private.jpg", contents, "image/jpeg")},
    )
    assert image.status_code == 200
    assert requests == []
    assert "文件已保存到本地" in image.json()["reply"]


def test_transcribed_emergency_follows_layer_zero(chat_client, monkeypatch):
    client, sender_id, _, database_path = chat_client

    async def transcribe(path):
        assert path.read_bytes() == b"local speech"
        return "胸口剧烈压榨痛喘不上气"

    def unexpected_cloud_request(request):
        pytest.fail("Emergency transcript reached the cloud")

    monkeypatch.setattr(client.app.state.chat.asr, "transcribe", transcribe)
    _install_transport(client, unexpected_cloud_request)
    response = client.post(
        "/debug/upload",
        data={"sender": "15550001"},
        files={"file": ("voice.ogg", b"local speech", "audio/ogg")},
    )
    assert response.status_code == 200
    assert response.json()["kind"] == "audio"
    assert "999" in response.json()["reply"]
    rows = _db_rows(database_path, "SELECT member_id, severity FROM symptom_logs")
    assert [tuple(row) for row in rows] == [(sender_id, "severe")]
