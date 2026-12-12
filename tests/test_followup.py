"""跟随话术：打完招呼后自动发一条，不再是只存草稿。"""
from resume_assistant.candidate_flow import run_candidate_flow
from resume_assistant.detail_screening import (
    AutoGreet,
    CandidateDetail,
    DetailScreeningConfig,
    FollowupPlan,
)
from resume_assistant.prefilter import CandidateCard, PrefilterConfig

MESSAGE = "您好，看到您的数学背景，方便发一份简历吗？"


class FollowupAdapter:
    def __init__(self, cards, followup_result=None):
        self.cards = list(cards)
        self.current = None
        self.greeted = []
        self.followups = []
        self.followup_result = followup_result or {"sent": True, "state": "editor_cleared"}

    def visible_cards(self):
        return self.cards

    def open_detail(self, card):
        self.current = card

    def read_detail(self):
        return CandidateDetail(
            candidate_id=self.current.candidate_id,
            school="某大学",
            major="数学与应用数学",
            education="本科",
            skills="Python",
        )

    def close_detail(self):
        pass

    def greet(self, card, verify_seconds=8.0):
        self.greeted.append(card.candidate_id)
        return {"sent": True, "state": "button_changed"}

    def send_followup(self, candidate_id, message, verify_seconds=8.0):
        self.followups.append({"candidate_id": candidate_id, "message": message})
        return self.followup_result


def _config(send_after="AFTER_GREETING", enabled=True, message=MESSAGE):
    return DetailScreeningConfig(
        job_requirements="",
        auto_greet=AutoGreet(enabled=True, require_ai=False),
        followup=FollowupPlan(
            enabled=enabled,
            message=message,
            send_after=send_after,
            requires_manual_confirmation=send_after != "AFTER_GREETING",
        ),
    )


def _run(adapter, config):
    return run_candidate_flow(
        adapter,
        PrefilterConfig(include_keywords=("Python",)),
        config,
        lambda detail, _: {"decision": "PASS"},
    )


def _card():
    return CandidateCard(candidate_id="c1", candidate_name="张三", other_text="Python 数学")


def test_followup_sent_right_after_greeting():
    adapter = FollowupAdapter([_card()])

    records = _run(adapter, _config())

    assert adapter.greeted == ["c1"]
    assert [item["message"] for item in adapter.followups] == [MESSAGE]
    assert adapter.followups[0]["candidate_id"] == "c1"
    assert records[0].followup_status == "SENT"


def test_followup_skipped_when_manual_approval():
    adapter = FollowupAdapter([_card()])

    records = _run(adapter, _config(send_after="MANUAL_APPROVAL"))

    assert adapter.followups == []
    assert records[0].followup_status == "DRAFT_READY"


def test_followup_skipped_when_disabled():
    adapter = FollowupAdapter([_card()])

    records = _run(adapter, _config(enabled=False))

    assert adapter.followups == []
    assert records[0].followup_status == "NOT_CONFIGURED"


def test_followup_not_confirmed_is_recorded():
    adapter = FollowupAdapter(
        [_card()], followup_result={"sent": False, "state": "send_not_unique"}
    )

    records = _run(adapter, _config())

    assert adapter.followups
    assert records[0].followup_status.startswith("NOT_CONFIRMED")
    assert records[0].followup_status != "SENT"


def test_followup_only_after_successful_greeting():
    class GreetFails(FollowupAdapter):
        def greet(self, card, verify_seconds=8.0):
            return {"sent": False, "state": "button_missing"}

    adapter = GreetFails([_card()])

    records = _run(adapter, _config())

    assert adapter.followups == []
    assert records[0].action == "DETAIL_PASS_GREET_FAILED"


def test_followup_plan_parses_after_greeting():
    plan = FollowupPlan.from_dict({
        "enabled": True,
        "message": MESSAGE,
        "send_after": "AFTER_GREETING",
    })

    assert plan.send_after == "AFTER_GREETING"
    assert plan.requires_manual_confirmation is False
    assert plan.to_dict()["requires_manual_confirmation"] is False


def test_followup_plan_defaults_to_manual():
    plan = FollowupPlan.from_dict({"enabled": True, "message": MESSAGE})

    assert plan.send_after == "MANUAL_APPROVAL"
    assert plan.requires_manual_confirmation is True


# ---------- 跟随发送后的页面收尾 ----------


class _FakeCdp:
    def __init__(self, url):
        self.url = url
        self.calls = []
        self.evaluated = []

    def evaluate(self, script):
        self.evaluated.append(script)
        if script == "location.href":
            return self.url
        return {"ok": True}

    def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "Page.navigate":
            self.url = params["url"]
        return {}


def _bare_adapter(cdp):
    from resume_assistant.live_boss import LiveBossAdapter

    adapter = object.__new__(LiveBossAdapter)
    adapter._cdp = cdp
    adapter._open_candidate_id = ""
    adapter._reload_count = 0
    adapter.max_reloads = 40
    return adapter


def test_restore_navigates_back_when_chat_page_opened():
    """「继续沟通」跳去聊天页后，必须自己回到牛人列表。"""
    cdp = _FakeCdp("https://www.zhipin.com/web/chat/index")
    adapter = _bare_adapter(cdp)
    adapter.visible_cards = lambda: [object()]

    adapter._restore_after_chat()

    assert cdp.url.endswith("/web/chat/recommend")
    assert ("Page.navigate", {"url": "https://www.zhipin.com/web/chat/recommend"}) in cdp.calls


def test_restore_closes_chat_drawer_when_still_on_list():
    cdp = _FakeCdp("https://www.zhipin.com/web/chat/recommend")
    adapter = _bare_adapter(cdp)

    adapter._restore_after_chat()

    assert not any(method == "Page.navigate" for method, _ in cdp.calls)
    assert any("chat-global-wrap" in script for script in cdp.evaluated)


def test_send_followup_always_restores_page():
    """发送失败也要收尾，否则下一位候选人根本点不到。"""
    cdp = _FakeCdp("https://www.zhipin.com/web/chat/recommend")
    adapter = _bare_adapter(cdp)
    restored = []
    adapter._followup_once = lambda *a, **k: {"sent": False, "state": "editor_not_found"}
    adapter._restore_after_chat = lambda: restored.append(True)

    result = adapter.send_followup("c1", "你好")

    assert result["sent"] is False
    assert restored == [True]
