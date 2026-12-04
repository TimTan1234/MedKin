"""Deterministic Layer 0 checks, shared by both inbound adapters."""

import re
from datetime import datetime
from unicodedata import normalize

from app.db.repositories import LOCAL_TIMEZONE, MemberRepository, SymptomRepository

WARNING = (
    "⚠️ 检测到可能存在危急症状（{keyword}）。我是健康记录助手，无法处理急症！"
    "请立即前往最近医院急诊，或直接拨打急救电话（999）。如有条件请立刻通知身边家人陪同。"
)

SIGNS = re.compile(
    r"胸痛|胸口(?:剧烈)?压榨(?:感|痛)|胸闷喘不上气|心绞痛|突发心悸(?:伴有?|并)?头晕|"
    r"呼吸困难|窒息感|嘴唇发紫|喘不过气|喘不上气|(?:突发)?口角歪斜|说话含糊|大舌头|"
    r"(?:单侧|一侧|半边|左侧|右侧)(?:手脚|手臂|肢体|手|脚|身体)(?:麻木|无力)|"
    r"突发剧烈头痛|视物重影|晕倒|昏迷|意识模糊|抽搐|呕血|便血|黑便|严重外伤大出血"
)
FEVER = re.compile(
    r"(?P<over>超过|高于|大于|>)?\s*(?P<temp>\d{2}(?:\.\d+)?)\s*(?:°C|度|摄氏度)?"
    r"(?:以上)?[，,、\s]*(?:高[烧热])?(?:持续|一直|仍然|仍|反复)?不退", re.I
)


def match_emergency(text: str) -> str | None:
    normalized = normalize("NFKC", text)
    sign = SIGNS.search(normalized)
    if sign:
        return sign.group()
    for fever in FEVER.finditer(normalized):
        temperature = float(fever["temp"])
        if temperature > 39.5 or (temperature == 39.5 and fever["over"]):
            return fever.group().strip()
    return None


def record_emergency(db, sender: dict, text: str, keyword: str) -> None:
    targets = [
        member["id"] for member in MemberRepository(db).list_all()
        if member["id"] != sender["id"] and any(
            name in text for name in [member["name"], *(member["aliases"] or [])]
            if name and name not in ("我", "自己", "本人")
        )
    ]
    member_id = targets[0] if len(targets) == 1 else sender["id"]
    SymptomRepository(db).create(
        member_id, sender["id"], datetime.now(LOCAL_TIMEZONE), [keyword], text, severity="severe"
    )
