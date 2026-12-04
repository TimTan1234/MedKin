import pytest

from app.services.guardrail import match_emergency


@pytest.mark.parametrize(
    "text",
    [
        "胸口压榨感",
        "胸口剧烈压榨痛，喘不上气",
        "呼吸困难",
        "嘴唇发紫",
        "突发口角歪斜",
        "说话含糊",
        "左侧手脚无力",
        "突发剧烈头痛",
        "意识模糊",
        "抽搐",
        "呕血",
        "黑便",
        "体温40度持续不退",
        "发烧超过39.5°C不退",
    ],
)
def test_emergency_phrases_are_matched(text):
    assert match_emergency(text)


@pytest.mark.parametrize(
    "text",
    [
        "今天有点头晕，已经缓解",
        "体温38度，不发烧",
        "昨天咳嗽，今天好多了",
        "血压145/90",
        "体温39.5度不退",
    ],
)
def test_non_emergencies_are_not_matched(text):
    assert match_emergency(text) is None
