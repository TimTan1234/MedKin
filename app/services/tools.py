"""Validated tool calls for family health recordkeeping."""

from datetime import date, datetime, timedelta
from sqlite3 import Connection
from typing import Annotated, Any, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from app.db.repositories import LOCAL_TIMEZONE, MedicationRepository, MemberRepository, SymptomRepository


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Metrics = dict[Text, Text | int | float | bool]


class _Target(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    target_member_name: Text | None = Field(default=None, description="家庭成员称呼或别名。")


class _SymptomInput(_Target):
    occurred_at: Text | None = Field(default=None, description="症状发生时间，ISO 8601 格式。")
    symptoms: list[Text] | None = Field(default=None, description="用户报告的症状标签。")
    severity: Literal["mild", "moderate", "severe"] | None = None
    metrics: Metrics | None = Field(default=None, description="用户报告的体征，如 {\"bp\": \"138/88\"}。")
    raw_summary: Text | None = Field(default=None, description="依据用户描述记录的简短摘要。")
    status: Literal["ongoing", "resolved"] | None = None

    @field_validator("occurred_at")
    @classmethod
    def check_occurred_at(cls, value: str | None) -> str | None:
        if value is not None:
            datetime.fromisoformat(value)
        return value


class _RecordSymptom(_SymptomInput):
    raw_summary: Text = Field(description="依据用户描述记录的简短摘要。")


class _MedicationInput(_Target):
    action: Literal["start", "stop"]
    drug_name: Text
    dosage: Text | None = None
    purpose: Text | None = None
    date: Text | None = Field(
        default=None, description="用户报告的开始或停止日期，YYYY-MM-DD，缺省时按今天登记。"
    )

    @field_validator("date")
    @classmethod
    def check_date(cls, value: str | None) -> str | None:
        return date.fromisoformat(value).isoformat() if value is not None else None


class _RecordsInput(_Target):
    days: int = Field(default=30, ge=1, le=3650, description="回看天数，默认为 30 天。")


_TOOL_INPUTS = {
    "record_symptom": (
        _RecordSymptom,
        "记录用户报告的症状或体征。代记时填写家庭成员称呼。",
    ),
    "correct_symptom": (
        _SymptomInput,
        "更正发送者登记的上一条症状记录。只填写有变化的字段，体征按键合并。"
        "若用户只说记错了，可以省略成员称呼以更正发送者最新登记的记录。",
    ),
    "record_medication": (
        _MedicationInput,
        "登记用户已经开始或停止的用药情况。按用户描述记录事实。",
    ),
    "query_records": (_RecordsInput, "查询指定成员近期的症状和用药。"),
    "visit_memo": (_RecordsInput, "整理指定成员已记录的症状、用药、慢病和过敏史，供就诊参考。"),
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": model.model_json_schema(),
        },
    }
    for name, (model, description) in _TOOL_INPUTS.items()
]


def _normalize(text: str) -> str:
    return normalize("NFKC", text).casefold().strip()


def _target_member(
    members: MemberRepository,
    sender: dict[str, Any],
    name: str | None,
) -> dict[str, Any]:
    if name is None:
        return sender
    target = _normalize(name)
    if target in {"我", "本人", "自己", "我自己", "self"}:
        return sender
    matches = members.search(name)
    exact = [
        member
        for member in matches
        if any(
            target == _normalize(alias)
            for alias in (member["name"], *(member["aliases"] or ()))
        )
    ]
    candidates = exact or matches
    if not candidates:
        raise ValueError("找不到这位家庭成员，请提供已登记的称呼。")
    if len(candidates) > 1:
        raise ValueError("这个称呼对应多位家庭成员，请提供更明确的称呼。")
    return candidates[0]


def _record_symptom(
    repo: SymptomRepository,
    sender_id: int,
    member: dict[str, Any],
    args: _RecordSymptom,
) -> dict[str, Any]:
    if not args.symptoms and not args.metrics:
        raise ValueError("请提供至少一项症状或体征。")
    log_id = repo.create(
        member["id"],
        sender_id,
        args.occurred_at or datetime.now(LOCAL_TIMEZONE),
        args.symptoms or [],
        args.raw_summary,
        severity=args.severity or "mild",
        metrics=args.metrics,
        status=args.status or "ongoing",
    )
    return {"record_id": log_id, "member_name": member["name"]}


def _correct_symptom(
    repo: SymptomRepository,
    members: MemberRepository,
    sender: dict[str, Any],
    args: _SymptomInput,
) -> dict[str, Any]:
    changes = args.model_dump(exclude={"target_member_name"}, exclude_none=True)
    if changes.get("metrics") == {}:
        del changes["metrics"]
    if not changes:
        raise ValueError("请提供需要更正的字段。")
    member_id = None
    if args.target_member_name is not None:
        member_id = _target_member(members, sender, args.target_member_name)["id"]
    record = repo.latest_reported_by(sender["id"], member_id=member_id)
    if record is None:
        raise ValueError("没有找到你登记的可更正症状记录。")
    if "metrics" in changes:
        changes["metrics"] = (record["metrics"] or {}) | changes["metrics"]
    member = members.get(record["member_id"])
    if member is None:
        raise ValueError("找不到这条记录对应的家庭成员。")
    repo.update(record["id"], **changes)
    return {"record_id": record["id"], "member_name": member["name"]}


def _record_medication(
    repo: MedicationRepository,
    member: dict[str, Any],
    args: _MedicationInput,
) -> dict[str, Any]:
    member_id = member["id"]
    matching = [
        medication
        for medication in repo.list_for_member(member_id)
        if _normalize(medication["drug_name"]) == _normalize(args.drug_name)
    ]
    active = [medication for medication in matching if medication["is_active"]]
    if len(active) > 1:
        raise ValueError("存在同名的用药记录，请先确认具体记录。")
    event_date = args.date or datetime.now(LOCAL_TIMEZONE).date().isoformat()
    changes = args.model_dump(include={"dosage", "purpose"}, exclude_none=True)
    if active:
        record = active[0]
        record_id = record["id"]
        if args.action == "stop":
            if record["start_date"] and event_date < record["start_date"]:
                raise ValueError("停止日期早于用药开始日期，请确认日期。")
            changes.update(end_date=event_date, is_active=False)
        elif args.date is not None:
            changes["start_date"] = event_date
        repo.update(record_id, **changes)
    elif args.action == "stop":
        existing = next((record for record in matching if record["end_date"] == event_date), None)
        if existing is None:
            record_id = repo.create(
                member_id,
                args.drug_name,
                end_date=event_date,
                is_active=False,
                **changes,
            )
        else:
            record_id = existing["id"]
            repo.update(record_id, **changes)
    else:
        record_id = repo.create(
            member_id,
            args.drug_name,
            start_date=event_date,
            **changes,
        )
    return {"record_id": record_id, "member_name": member["name"], "action": args.action}


def _query_records(conn: Connection, member: dict[str, Any], days: int) -> dict[str, Any]:
    now = datetime.now(LOCAL_TIMEZONE)
    since = now - timedelta(days=days)
    first_date = since.date().isoformat()
    last_date = now.date().isoformat()
    symptom_fields = ("id", "occurred_at", "symptoms", "severity", "metrics", "status")
    medication_fields = ("id", "drug_name", "dosage", "purpose", "start_date", "end_date", "is_active")
    symptoms = []
    for record in SymptomRepository(conn).list_for_member(member["id"], since=since, until=now):
        item = {field: record[field] for field in symptom_fields}
        if not record["metrics"]:
            item["raw_summary"] = record["raw_summary"]
        symptoms.append(item)
    medications = []
    for record in MedicationRepository(conn).list_for_member(member["id"]):
        start = record["start_date"] or record["end_date"] or record["created_at"][:10]
        end = record["end_date"] or (last_date if record["is_active"] else start)
        if start <= last_date and end >= first_date:
            medications.append({field: record[field] for field in medication_fields})
    return {
        "member_name": member["name"],
        "days": days,
        "since": since.isoformat(),
        "until": now.isoformat(),
        "symptoms": symptoms,
        "medications": medications,
    }


def execute_tool(conn: Connection, sender_id: int, name: str, args: dict) -> dict[str, Any]:
    """Validate a tool call, resolve its member, and run it against local records."""
    if name not in _TOOL_INPUTS:
        raise ValueError("未知的健康记录工具。")
    model, _ = _TOOL_INPUTS[name]
    try:
        parsed = model.model_validate(args)
    except ValidationError as error:
        raise ValueError("健康记录工具收到无效参数，请检查字段和格式。") from error

    members = MemberRepository(conn)
    if name in {"query_records", "visit_memo"}:
        sender = members.get(sender_id)
        if sender is None:
            raise ValueError("发送者尚未登记。")
        member = _target_member(members, sender, parsed.target_member_name)
        records = _query_records(conn, member, parsed.days)
        if name == "visit_memo":
            records.update(
                title="就诊备忘录",
                chronic_conditions=member["chronic_conditions"] or [],
                allergies=member["allergies"] or [],
            )
        return records

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        sender = members.get(sender_id)
        if sender is None:
            raise ValueError("发送者尚未登记。")
        if name == "correct_symptom":
            return _correct_symptom(SymptomRepository(conn), members, sender, parsed)
        member = _target_member(members, sender, parsed.target_member_name)
        if name == "record_symptom":
            return _record_symptom(SymptomRepository(conn), sender_id, member, parsed)
        return _record_medication(MedicationRepository(conn), member, parsed)
