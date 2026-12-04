from contextlib import closing
from datetime import datetime, timedelta

import pytest

from app.db.database import connect
from app.db.repositories import LOCAL_TIMEZONE, MemberRepository, MedicationRepository, SymptomRepository
from app.services.tools import execute_tool


@pytest.fixture
def family():
    with closing(connect(":memory:")) as conn:
        members = MemberRepository(conn)
        sender = members.create("12025550101", "小王")
        mom = members.create("12025550102", "妈妈", aliases=["我妈"], allergies=["青霉素"])
        dad = members.create("12025550103", "爸爸", aliases=["我爸"])
        yield conn, sender, mom, dad


def test_symptom_correction_respects_reporter_and_target(family):
    conn, sender, mom, dad = family
    recorded = execute_tool(
        conn,
        sender,
        "record_symptom",
        {
            "target_member_name": "我妈",
            "symptoms": ["失眠"],
            "metrics": {"bp": "148/92", "temp_c": 37.2},
            "raw_summary": "昨晚没睡好，早上血压 148/92",
        },
    )
    other_report = execute_tool(
        conn,
        dad,
        "record_symptom",
        {
            "target_member_name": "妈妈",
            "metrics": {"bp": "120/80"},
            "raw_summary": "血压 120/80",
        },
    )
    with pytest.raises(ValueError):
        execute_tool(
            conn, sender, "correct_symptom", {"target_member_name": "爸爸", "metrics": {"bp": "138/88"}}
        )
    correction = execute_tool(conn, sender, "correct_symptom", {"metrics": {"bp": "138/88"}})
    assert correction == recorded

    symptoms = SymptomRepository(conn)
    changed = symptoms.get(recorded["record_id"])
    assert (changed["member_id"], changed["reported_by"]) == (mom, sender)
    assert changed["metrics"] == {"bp": "138/88", "temp_c": 37.2}
    assert symptoms.get(other_report["record_id"])["metrics"] == {"bp": "120/80"}

    memo = execute_tool(conn, sender, "visit_memo", {"target_member_name": "我妈"})
    assert memo["title"] == "就诊备忘录"
    assert memo["allergies"] == ["青霉素"]
    assert "148/92" not in str(memo)


def test_ambiguous_alias_blocks_mutation_but_self_resolves(family):
    conn, sender, mom, dad = family
    members = MemberRepository(conn)
    members.update(mom, aliases=["家长"])
    members.update(dad, aliases=["家长"])
    with pytest.raises(ValueError, match="多位家庭成员"):
        execute_tool(
            conn,
            sender,
            "record_symptom",
            {"target_member_name": "家长", "symptoms": ["头晕"], "raw_summary": "头晕"},
        )
    assert SymptomRepository(conn).latest_reported_by(sender) is None
    result = execute_tool(
        conn,
        sender,
        "record_symptom",
        {"target_member_name": "我", "symptoms": ["头晕"], "raw_summary": "头晕"},
    )
    assert SymptomRepository(conn).get(result["record_id"])["member_id"] == sender


def test_medication_query_includes_recent_stops_and_current_courses(family):
    conn, sender, mom, _ = family
    today = datetime.now(LOCAL_TIMEZONE).date()
    two_days_ago = (today - timedelta(days=2)).isoformat()
    older = (today - timedelta(days=80)).isoformat()

    def record(action, drug, occurrence, **extra):
        return execute_tool(
            conn,
            sender,
            "record_medication",
            {
                "target_member_name": "我妈",
                "action": action,
                "drug_name": drug,
                "date": occurrence,
                **extra,
            },
        )["record_id"]

    current = record("start", "测试药甲", older, dosage="记录剂量")
    assert record("start", "测试药甲", older) == current
    recent_stop = record("stop", "测试药乙", two_days_ago)
    assert record("stop", "测试药乙", two_days_ago) == recent_stop
    record("stop", "测试药丙", older)
    started = record("start", "测试药丁", older)
    assert record("stop", "测试药丁", two_days_ago) == started

    medications = MedicationRepository(conn)
    stopped = medications.get(recent_stop)
    assert stopped["member_id"] == mom
    assert stopped["start_date"] is None
    assert stopped["end_date"] == two_days_ago
    assert not stopped["is_active"]

    recent = execute_tool(conn, sender, "query_records", {"target_member_name": "我妈", "days": 30})
    assert {medication["id"] for medication in recent["medications"]} == {current, recent_stop, started}
