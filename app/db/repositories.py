"""Persistence for family health records."""

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any
from unicodedata import normalize


LOCAL_TIMEZONE = timezone(timedelta(hours=8))
JSON_FIELDS = {"aliases", "chronic_conditions", "allergies", "symptoms", "metrics", "file_paths"}
Record = dict[str, Any]


def _timestamp(value: datetime | str | None = None) -> str:
    if value is None:
        return datetime.now(LOCAL_TIMEZONE).isoformat()
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TIMEZONE)
    return value.astimezone(LOCAL_TIMEZONE).isoformat()


def _date_string(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return value.isoformat()


def _search_text(value: str) -> str:
    return normalize("NFKC", value).casefold().strip()


def _record(row: sqlite3.Row) -> Record:
    record = dict(row)
    for field in JSON_FIELDS.intersection(record):
        if record[field] is not None:
            record[field] = json.loads(record[field])
    return record


def _parameters(values: Mapping[str, object]) -> tuple[object, ...]:
    return tuple(
        json.dumps(value, ensure_ascii=False) if field in JSON_FIELDS and value is not None else value
        for field, value in values.items()
    )


class _Repository:
    table: str
    editable_fields: frozenset[str] = frozenset()

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def _one(self, sql: str, parameters: Sequence[object] = ()) -> Record | None:
        row = self._connection.execute(sql, parameters).fetchone()
        return _record(row) if row is not None else None

    def _many(self, sql: str, parameters: Sequence[object] = ()) -> list[Record]:
        return [_record(row) for row in self._connection.execute(sql, parameters)]

    def _get(self, record_id: int) -> Record | None:
        return self._one(f"SELECT * FROM {self.table} WHERE id = ?", (record_id,))

    def _insert_row(self, values: Mapping[str, object]) -> int:
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        cursor = self._connection.execute(
            f"INSERT INTO {self.table} ({columns}) VALUES ({placeholders})",
            _parameters(values),
        )
        return int(cursor.lastrowid)

    def _update(self, record_id: int, changes: Mapping[str, object]) -> bool:
        if not changes:
            return False
        unknown = set(changes) - self.editable_fields
        if unknown:
            raise ValueError(f"Cannot update fields: {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{field} = ?" for field in changes)
        with self._connection:
            cursor = self._connection.execute(
                f"UPDATE {self.table} SET {assignments} WHERE id = ?",
                (*_parameters(changes), record_id),
            )
            return cursor.rowcount > 0


class MemberRepository(_Repository):
    table = "members"
    editable_fields = frozenset(
        {"phone_number", "name", "aliases", "birth_year", "gender", "chronic_conditions", "allergies"}
    )

    def create(
        self,
        phone_number: str,
        name: str,
        *,
        aliases: Sequence[str] | None = None,
        birth_year: int | None = None,
        gender: str | None = None,
        chronic_conditions: Sequence[str] | None = None,
        allergies: Sequence[str] | None = None,
        created_at: datetime | str | None = None,
    ) -> int:
        with self._connection:
            return self._insert_row({
                "phone_number": phone_number,
                "name": name,
                "aliases": list(aliases or ()),
                "birth_year": birth_year,
                "gender": gender,
                "chronic_conditions": list(chronic_conditions or ()),
                "allergies": list(allergies or ()),
                "created_at": _timestamp(created_at),
            })

    def get(self, member_id: int) -> Record | None:
        return self._get(member_id)

    def get_by_phone(self, phone_number: str) -> Record | None:
        return self._one("SELECT * FROM members WHERE phone_number = ?", (phone_number,))

    def list_all(self) -> list[Record]:
        return self._many("SELECT * FROM members ORDER BY id")

    def search(self, query: str) -> list[Record]:
        """Match a substring of a member name or individual alias."""
        term = _search_text(query)
        if not term:
            return []
        return [
            member
            for member in self.list_all()
            if any(
                term in _search_text(name)
                for name in (member["name"], *(member["aliases"] or ()))
            )
        ]

    def update(self, member_id: int, **changes: object) -> bool:
        return self._update(member_id, changes)


class ConversationRepository(_Repository):
    table = "conversations"

    def add(
        self,
        member_id: int,
        role: str,
        content: str,
        *,
        media_type: str = "text",
        created_at: datetime | str | None = None,
    ) -> int:
        with self._connection:
            return self._insert_row({
                "member_id": member_id,
                "role": role,
                "content": content,
                "media_type": media_type,
                "created_at": _timestamp(created_at),
            })

    def add_turn(self, member_id: int, text: str, reply: str) -> None:
        now = _timestamp()
        with self._connection:
            self._connection.executemany(
                "INSERT INTO conversations(member_id, role, content, created_at) VALUES(?, ?, ?, ?)",
                [(member_id, "user", text, now), (member_id, "assistant", reply, now)],
            )

    def recent(self, member_id: int, limit: int = 10) -> list[Record]:
        """Return at most limit messages in chronological order."""
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        records = self._many(
            """
            SELECT * FROM conversations
            WHERE member_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (member_id, limit),
        )
        return records[::-1]


class SymptomRepository(_Repository):
    table = "symptom_logs"
    editable_fields = frozenset(
        {"member_id", "reported_by", "occurred_at", "symptoms", "severity", "metrics", "raw_summary", "status"}
    )

    def create(
        self,
        member_id: int,
        reported_by: int,
        occurred_at: datetime | str,
        symptoms: Sequence[str],
        raw_summary: str,
        *,
        severity: str = "mild",
        metrics: Mapping[str, Any] | None = None,
        status: str = "ongoing",
        created_at: datetime | str | None = None,
    ) -> int:
        with self._connection:
            return self._insert_row({
                "member_id": member_id,
                "reported_by": reported_by,
                "occurred_at": _timestamp(occurred_at),
                "symptoms": list(symptoms),
                "severity": severity,
                "metrics": dict(metrics or {}),
                "raw_summary": raw_summary,
                "status": status,
                "created_at": _timestamp(created_at),
            })

    def get(self, log_id: int) -> Record | None:
        return self._get(log_id)

    def latest_reported_by(self, reporter_id: int, *, member_id: int | None = None) -> Record | None:
        sql = "SELECT * FROM symptom_logs WHERE reported_by = ?"
        parameters = (reporter_id,)
        if member_id is not None:
            sql += " AND member_id = ?"
            parameters += (member_id,)
        return self._one(sql + " ORDER BY id DESC LIMIT 1", parameters)

    def list_for_member(
        self,
        member_id: int,
        *,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
    ) -> list[Record]:
        filters = ["member_id = ?"]
        parameters: list[int | str] = [member_id]
        if since is not None:
            filters.append("occurred_at >= ?")
            parameters.append(_timestamp(since))
        if until is not None:
            filters.append("occurred_at <= ?")
            parameters.append(_timestamp(until))
        where = " AND ".join(filters)
        return self._many(
            f"SELECT * FROM symptom_logs WHERE {where} ORDER BY occurred_at DESC, id DESC",
            parameters,
        )

    def update(self, log_id: int, **changes: Any) -> bool:
        if "occurred_at" in changes and changes["occurred_at"] is not None:
            changes["occurred_at"] = _timestamp(changes["occurred_at"])
        return self._update(log_id, changes)


class MedicationRepository(_Repository):
    table = "medications"
    editable_fields = frozenset(
        {"member_id", "drug_name", "dosage", "purpose", "start_date", "end_date", "is_active"}
    )

    def create(
        self,
        member_id: int,
        drug_name: str,
        *,
        dosage: str = "",
        purpose: str = "",
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        is_active: bool = True,
        created_at: datetime | str | None = None,
    ) -> int:
        with self._connection:
            return self._insert_row({
                "member_id": member_id,
                "drug_name": drug_name,
                "dosage": dosage,
                "purpose": purpose,
                "start_date": _date_string(start_date),
                "end_date": _date_string(end_date),
                "is_active": is_active,
                "created_at": _timestamp(created_at),
            })

    def get(self, medication_id: int) -> Record | None:
        return self._get(medication_id)

    def list_for_member(self, member_id: int, *, active_only: bool = False) -> list[Record]:
        active_clause = " AND is_active = 1" if active_only else ""
        return self._many(
            f"SELECT * FROM medications WHERE member_id = ?{active_clause} ORDER BY created_at DESC, id DESC",
            (member_id,),
        )

    def update(self, medication_id: int, **changes: Any) -> bool:
        for field in ("start_date", "end_date"):
            if field in changes:
                changes[field] = _date_string(changes[field])
        return self._update(medication_id, changes)


class CheckupRepository(_Repository):
    table = "checkup_reports"

    def create_report(
        self,
        member_id: int,
        report_date: date | str,
        file_paths: Sequence[str],
        items: Iterable[Mapping[str, object]] = (),
        *,
        hospital: str = "",
        ai_summary: str = "",
        status: str = "completed",
        created_at: datetime | str | None = None,
    ) -> int:
        """Persist the report and its items in one transaction."""
        stored_date = _date_string(report_date)
        with self._connection:
            report_id = self._insert_row({
                "member_id": member_id,
                "report_date": stored_date,
                "hospital": hospital,
                "file_paths": list(file_paths),
                "ai_summary": ai_summary,
                "status": status,
                "created_at": _timestamp(created_at),
            })
            self._connection.executemany(
                """
                INSERT INTO checkup_items (
                    report_id, member_id, report_date, item_code, item_name,
                    value_num, value_text, unit, ref_range, flag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        report_id,
                        member_id,
                        stored_date,
                        item.get("item_code", ""),
                        item["item_name"],
                        item.get("value_num"),
                        item["value_text"],
                        item.get("unit", ""),
                        item.get("ref_range", ""),
                        item.get("flag", "normal"),
                    )
                    for item in items
                ),
            )
            return report_id

    def get_report(self, report_id: int) -> Record | None:
        return self._get(report_id)

    def list_items(self, report_id: int) -> list[Record]:
        return self._many(
            "SELECT * FROM checkup_items WHERE report_id = ? ORDER BY id",
            (report_id,),
        )

    def trend(
        self,
        member_id: int,
        *,
        item_code: str | None = None,
        item_name: str | None = None,
    ) -> list[Record]:
        """Find exact code or name matches for one member, oldest first."""
        selectors: list[str] = []
        parameters: list[int | str] = [member_id]
        if item_code:
            selectors.append("item_code = ?")
            parameters.append(item_code)
        if item_name:
            selectors.append("item_name = ?")
            parameters.append(item_name)
        if not selectors:
            raise ValueError("An item code or item name is required")
        match = " OR ".join(selectors)
        return self._many(
            f"""
            SELECT * FROM checkup_items
            WHERE member_id = ? AND ({match})
            ORDER BY report_date, id
            """,
            parameters,
        )
