"""Phase 1 coverage for SQLite setup and repository behavior."""

import sqlite3

import pytest

from app.db.database import connect
from app.db.repositories import (
    CheckupRepository,
    ConversationRepository,
    MemberRepository,
    MedicationRepository,
    SymptomRepository,
)


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "health.db")
    yield conn
    conn.close()


@pytest.fixture
def repos(db):
    return {
        "members": MemberRepository(db),
        "conversations": ConversationRepository(db),
        "symptoms": SymptomRepository(db),
        "medications": MedicationRepository(db),
        "checkups": CheckupRepository(db),
    }


def make_member(repo, phone, name, **kwargs):
    return repo.create(phone, name, created_at="2026-12-04T10:30:00+08:00", **kwargs)


def test_connect_initializes_schema_and_sqlite_pragmas(db):
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"members", "conversations", "symptom_logs", "checkup_reports", "checkup_items", "medications"} <= tables


def test_member_crud_and_alias_search(repos):
    members = repos["members"]
    mom = make_member(members, "60123456789", "妈妈", aliases=["我妈", "老妈"], birth_year=1960, gender="F", chronic_conditions=["高血压"], allergies=["青霉素"])
    make_member(members, "60111111111", "爸爸", aliases=["老爸"])

    row = members.get(mom)
    assert row["aliases"] == ["我妈", "老妈"]
    assert row["chronic_conditions"] == ["高血压"]
    assert row["allergies"] == ["青霉素"]
    assert members.get_by_phone("60123456789")["id"] == mom
    assert {r["name"] for r in members.search("老妈")} == {"妈妈"}
    assert len(members.list_all()) == 2
    assert members.update(mom, name="妈妈（李女士）") is True
    assert members.get(mom)["name"] == "妈妈（李女士）"
    assert members.update(9999, name="不存在") is False
    with pytest.raises(sqlite3.IntegrityError):
        make_member(members, "60123456789", "重复手机号")


def test_conversation_recent_is_limited_and_chronological(repos):
    members = repos["members"]
    member = make_member(members, "60000000001", "我")
    conv = repos["conversations"]
    for i in range(4):
        conv.add(member, "user" if i % 2 == 0 else "assistant", f"消息{i}", created_at=f"2026-12-04T10:3{i}:00+08:00")
    recent = conv.recent(member, limit=2)
    assert [row["content"] for row in recent] == ["消息2", "消息3"]


def test_symptom_create_update_and_member_filters(repos):
    members = repos["members"]
    member = make_member(members, "60000000002", "妈妈")
    reporter = make_member(members, "60000000003", "我")
    symptoms = repos["symptoms"]
    log_id = symptoms.create(member, reporter, "2026-12-03T08:00:00+08:00", ["头晕", "失眠"], "昨晚没睡好", severity="moderate", metrics={"bp": "145/90"}, created_at="2026-12-04T10:30:00+08:00")
    row = symptoms.get(log_id)
    assert row["symptoms"] == ["头晕", "失眠"]
    assert row["metrics"] == {"bp": "145/90"}
    assert symptoms.list_for_member(member, since="2026-12-03T00:00:00+08:00")[0]["id"] == log_id
    assert symptoms.update(log_id, status="resolved", severity="mild")
    assert symptoms.get(log_id)["status"] == "resolved"
    with pytest.raises(sqlite3.IntegrityError):
        symptoms.create(99999, reporter, "2026-12-03T08:00:00+08:00", ["咳嗽"], "记录")


def test_medication_crud_and_active_filter(repos):
    members = repos["members"]
    member = make_member(members, "60000000004", "爸爸")
    meds = repos["medications"]
    med_id = meds.create(member, "氨氯地平", dosage="每日一次", purpose="降压", start_date="2026-01-01", created_at="2026-12-04T10:30:00+08:00")
    assert meds.get(med_id)["is_active"] == 1
    assert len(meds.list_for_member(member, active_only=True)) == 1
    assert meds.update(med_id, is_active=False, end_date="2026-12-01")
    assert meds.list_for_member(member, active_only=True) == []
    assert meds.get(med_id)["is_active"] == 0


def test_checkup_batch_insert_and_trends_by_code_or_name(repos):
    members = repos["members"]
    member = make_member(members, "60000000005", "我")
    other_member = make_member(members, "60000000007", "爸爸")
    checkups = repos["checkups"]
    older = checkups.create_report(member, "2024-06-01", ["reports/2024.pdf"], items=[
        {"item_code": "LDL-C", "item_name": "低密度脂蛋白胆固醇", "value_num": 3.2, "value_text": "3.2", "unit": "mmol/L", "flag": "normal"},
        {"item_code": "GLU", "item_name": "空腹血糖", "value_num": 5.1, "value_text": "5.1"},
    ], hospital="社区医院", created_at="2024-06-02T09:00:00+08:00")
    newer = checkups.create_report(member, "2025-06-01", ["reports/2025.pdf"], items=[
        {"item_code": "LDL-C", "item_name": "低密度脂蛋白胆固醇", "value_num": 3.8, "value_text": "3.8", "unit": "mmol/L", "flag": "high"},
    ], created_at="2025-06-02T09:00:00+08:00")
    checkups.create_report(
        other_member,
        "2025-06-01",
        ["reports/other-2025.pdf"],
        items=[{
            "item_code": "LDL-C",
            "item_name": "低密度脂蛋白胆固醇",
            "value_num": 9.9,
            "value_text": "9.9",
        }],
    )
    report = checkups.get_report(newer)
    assert report["file_paths"] == ["reports/2025.pdf"]
    assert checkups.list_items(newer)[0]["value_num"] == 3.8
    by_code = checkups.trend(member, item_code="LDL-C")
    assert [row["report_date"] for row in by_code] == ["2024-06-01", "2025-06-01"]
    assert [row["value_num"] for row in checkups.trend(member, item_name="低密度脂蛋白胆固醇")] == [3.2, 3.8]
    assert len(checkups.trend(member, item_code="LDL-C", item_name="空腹血糖")) == 3
    assert all(row["member_id"] == member for row in by_code)
    assert older != newer


def test_checkup_report_and_items_rollback_together_on_invalid_item(repos, db):
    members = repos["members"]
    member = make_member(members, "60000000008", "我")
    checkups = repos["checkups"]

    with pytest.raises(sqlite3.IntegrityError):
        checkups.create_report(
            member,
            "2026-06-01",
            ["reports/invalid.pdf"],
            items=[
                {
                    "item_code": "ALT",
                    "item_name": "谷丙转氨酶",
                    "value_num": 20.0,
                    "value_text": "20",
                },
                {
                    "item_code": "AST",
                    "item_name": "谷草转氨酶",
                    "value_num": 18.0,
                    "value_text": "18",
                    "flag": "not-a-valid-flag",
                },
            ],
        )

    assert db.execute(
        "SELECT COUNT(*) FROM checkup_reports WHERE member_id=?",
        (member,),
    ).fetchone()[0] == 0
    assert db.execute(
        "SELECT COUNT(*) FROM checkup_items WHERE member_id=?",
        (member,),
    ).fetchone()[0] == 0


def test_foreign_key_cascades_delete_member(repos, db):
    members = repos["members"]
    member = make_member(members, "60000000006", "待删除")
    repos["conversations"].add(member, "user", "记录")
    repos["medications"].create(member, "药物", created_at="2026-12-04T10:30:00+08:00")
    db.execute("DELETE FROM members WHERE id=?", (member,))
    db.commit()
    assert db.execute("SELECT COUNT(*) FROM conversations WHERE member_id=?", (member,)).fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM medications WHERE member_id=?", (member,)).fetchone()[0] == 0
