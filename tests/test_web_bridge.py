import json

import pytest

from resume_assistant import web_bridge
from resume_assistant.detail_screening import CandidateDetail, DetailScreeningResult
from resume_assistant.prefilter import CandidateCard, PrefilterResult


@pytest.fixture(autouse=True)
def isolated_web_bridge_root(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)


DETAIL_CONFIG = {
    "version": 1,
    "job_name": "数学方向",
    "job_requirements": "必须会 Python",
    "required_signals": ["Python"],
    "preferred_signals": ["数学"],
    "auto_greet": {"enabled": False, "max_per_run": 5, "verify_seconds": 8.0},
}

PREFILTER_CONFIG = {
    "version": 1,
    "job_name": "数学方向",
    "include_keywords": ["Python"],
    "major_keywords": ["数学与应用数学"],
    "major_policy": "optional",
    "school_policy": "ignore",
}


def _prepare_root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "detail_screening.json").write_text(
        json.dumps(DETAIL_CONFIG, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "config" / "prefilter.json").write_text(
        json.dumps(PREFILTER_CONFIG, ensure_ascii=False), encoding="utf-8"
    )
    return tmp_path


def test_config_payload_reads_both_files(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))
    payload = web_bridge._config_payload()

    assert payload["job_requirements"] == "必须会 Python"
    assert payload["keywords"] == ["Python"]
    assert payload["auto_greet"]["enabled"] is False


def test_save_keeps_other_fields_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    result = web_bridge._save_payload({"job_requirements": "新的 JD"})
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )

    assert result["ok"] is True
    assert saved["job_requirements"] == "新的 JD"
    # 未提交的字段必须原样保留，否则保存一次 JD 就会把 signals 清空。
    assert saved["required_signals"] == ["Python"]
    assert saved["auto_greet"]["max_per_run"] == 5


def test_save_keywords_accepts_chinese_separator(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_payload({"keywords": "Python，数学、运筹学"})
    saved = json.loads(
        (tmp_path / "config" / "prefilter.json").read_text(encoding="utf-8")
    )

    assert saved["include_keywords"] == ["Python", "数学", "运筹学"]


def test_save_toggles_auto_greet(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_payload({"auto_greet_enabled": True})
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )

    assert saved["auto_greet"]["enabled"] is True
    assert saved["auto_greet"]["max_per_run"] == 5


def test_record_payload_marks_greeting_action():
    class Record:
        candidate_id = "c1"
        card = CandidateCard(candidate_id="c1", candidate_name="张三", major="数学")
        prefilter = PrefilterResult("OPEN_DETAIL", matched_keywords=("其他:Python",), reason="命中")
        ai_result = DetailScreeningResult(
            decision="PASS", evidence=("写了 Python",), reason="数学 + Python"
        )
        action = "DETAIL_PASS_GREETED"
        duration_seconds = 12.34
        error = ""

    payload = web_bridge._record_payload(Record())

    assert payload["name"] == "张三"
    assert payload["detail"] == "PASS"
    assert payload["greeted"] is True
    assert payload["greet_status"] == "已打招呼"
    assert payload["evidence"] == ["写了 Python"]
    assert payload["duration"] == 12.3


def test_start_run_refuses_concurrent_run():
    state = web_bridge._RunState()
    state.running = True

    result = web_bridge._start_run(state, {"limit": 5})

    assert result["ok"] is False
    assert "还没结束" in result["error"]


def test_start_run_sets_total_and_clamps_limit(tmp_path, monkeypatch):
    # 这个用例会真的写 data/console.log；必须把 ROOT 指到临时目录，
    # 否则生产日志里会出现一条"开始运行：本轮 100 人"，让人以为真跑过。
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    started = {}

    class FakeThread:
        def __init__(self, target, args, daemon):
            started["target"] = target
            started["args"] = args
            started["daemon"] = daemon

        def start(self):
            started["started"] = True

    monkeypatch.setattr(web_bridge.threading, "Thread", FakeThread)
    state = web_bridge._RunState()

    result = web_bridge._start_run(state, {"limit": 999})

    assert result["ok"] is True and result["limit"] == 100 and result["demo"] is False
    assert state.total == 100
    assert started["started"] is True


import threading
import time

from resume_assistant.candidate_flow import ScreeningRecord
from resume_assistant.detail_screening import CandidateDetail, DetailScreeningResult
from resume_assistant.prefilter import CandidateCard, PrefilterResult


def _review_record(candidate_id="c1"):
    return ScreeningRecord(
        candidate_id=candidate_id,
        card=CandidateCard(candidate_id=candidate_id, candidate_name="张三"),
        prefilter=PrefilterResult("OPEN_DETAIL", reason="命中"),
        detail=CandidateDetail(candidate_id=candidate_id, major="数学"),
        ai_result=DetailScreeningResult(
            decision="REVIEW", reason="证据不足", missing=("近期工作",)
        ),
        action="DETAIL_REVIEW",
        duration_seconds=1.0,
    )


def test_review_gate_times_out_to_continue():
    gate = web_bridge._ReviewGate()
    started = time.time()

    decision = gate.wait(_review_record(), 1.0)

    assert decision == "continue"
    assert time.time() - started >= 0.9


def test_review_gate_resolves_early():
    gate = web_bridge._ReviewGate()
    threading.Timer(0.1, lambda: gate.resolve("stop")).start()

    assert gate.wait(_review_record(), 5.0) == "stop"


def test_review_gate_snapshot_reports_remaining():
    gate = web_bridge._ReviewGate()
    threading.Timer(0.2, lambda: gate.resolve("continue")).start()

    threading.Thread(target=lambda: gate.wait(_review_record(), 5.0)).start()
    time.sleep(0.05)
    snap = gate.snapshot()

    assert snap["active"] is True
    assert snap["name"] == "张三"
    assert snap["remaining"] >= 0


def test_review_without_waiting_is_noop():
    gate = web_bridge._ReviewGate()

    assert gate.resolve("continue") is False
    assert gate.snapshot() == {"active": False}


def test_record_payload_exposes_resume_fields():
    """学历、技能、项目这些详情里读到的字段必须传给页面。"""
    record = _review_record("c9")
    record = ScreeningRecord(
        **{
            **record.__dict__,
            "detail": CandidateDetail(
                candidate_id="c9",
                school="示例大学",
                major="数学与应用数学",
                education="硕士",
                skills="Python、MATLAB、数值分析",
                summary="研究方向偏微分方程",
            ),
        }
    )

    payload = web_bridge._record_payload(record)

    assert payload["education"] == "硕士"
    assert payload["school"] == "示例大学"
    assert "MATLAB" in payload["skills"]
    assert payload["greeted"] is False
    assert payload["greet_status"] == "未发送·待你判断"
    assert payload["subtitle"] == "硕士 · 数学与应用数学 · 示例大学"


def test_bridge_js_renders_chinese_status():
    assert "greetBadge" in web_bridge.BRIDGE_JS
    assert "greet_status" in web_bridge.BRIDGE_JS
    assert "cardLabel" in web_bridge.BRIDGE_JS
    assert "待接入" in web_bridge.BRIDGE_JS


def test_save_followup_enabled_means_auto_send(tmp_path, monkeypatch):
    """页面开关打开 = 打完招呼自动发；关掉才是草稿。"""
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_payload(
        {"followup_enabled": True, "followup_message": "您好，看到您有数学背景……"}
    )
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )

    assert saved["followup"]["enabled"] is True
    assert "数学背景" in saved["followup"]["message"]
    assert saved["followup"]["send_after"] == "AFTER_GREETING"
    assert saved["followup"]["requires_manual_confirmation"] is False


def test_save_followup_disabled_keeps_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_payload(
        {"followup_enabled": False, "followup_message": "您好，看到您有数学背景……"}
    )
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )

    assert saved["followup"]["send_after"] == "MANUAL_APPROVAL"
    assert saved["followup"]["requires_manual_confirmation"] is True


def test_save_skip_colleague_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_payload({"skip_colleague": False})
    saved = json.loads(
        (tmp_path / "config" / "prefilter.json").read_text(encoding="utf-8")
    )

    assert saved["skip_colleague_contacted"] is False


def test_config_payload_exposes_followup_and_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    payload = web_bridge._config_payload()

    assert "followup" in payload
    assert payload["skip_colleague"] is True


def test_bridge_js_wires_new_controls():
    for needle in ("followup_enabled", "followup_message", "skip_colleague", "cardBadge"):
        assert needle in web_bridge.BRIDGE_JS


def test_console_config_maps_to_files(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_from_console({
        "requirements": "必须会 Python，数学背景优先",
        "skills": ["Python", "数学"],
        "followupEnabled": True,
        "followup": "您好，看到您的数学背景",
        "roundSize": 8,
    })

    detail = json.loads((tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    prefilter = json.loads((tmp_path / "config" / "prefilter.json").read_text(encoding="utf-8"))

    assert "数学背景优先" in detail["job_requirements"]
    assert detail["followup"]["enabled"] is True
    assert prefilter["include_keywords"] == ["Python", "数学"]


def test_pause_and_stop_require_running():
    state = web_bridge._RunState()

    assert state.set_paused(True) is False
    assert state.request_stop() is False

    state.running = True
    assert state.set_paused(True) is True
    assert state.snapshot()["run_state"] == "paused"
    assert state.set_paused(False) is True
    assert state.snapshot()["run_state"] == "running"
    assert state.request_stop() is True
    assert state.stop_requested is True


def test_demo_adapter_produces_readable_candidates():
    adapter = web_bridge._DemoAdapter(3)

    cards = adapter.visible_cards()
    assert len(cards) == 3

    adapter.open_detail(cards[0])
    detail = adapter.read_detail()
    assert detail.candidate_id == cards[0].candidate_id
    assert detail.skills
    adapter.close_detail()


def test_logs_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()

    web_bridge.log_event("error", "模拟一次报错")
    lines = web_bridge.read_logs(10)

    assert lines and lines[-1]["message"] == "模拟一次报错"
    assert lines[-1]["level"] == "error"


def test_risk_state_without_browser(monkeypatch):
    monkeypatch.setattr(web_bridge, "_find_browser", lambda: (None, ""))
    assert web_bridge._risk_state()["active"] is False


def test_risk_state_detects_verification_page(monkeypatch):
    monkeypatch.setattr(web_bridge, "_find_browser", lambda: (object(), "http://127.0.0.1:9237"))
    monkeypatch.setattr(
        web_bridge,
        "_page_hint",
        lambda browser: "https://www.zhipin.com/web/passport/zp/verify.html?callbackUrl=x",
    )

    risk = web_bridge._risk_state()

    assert risk["active"] is True
    assert risk["type"] == "verification"
    assert "验证" in risk["title"]


def test_risk_state_detects_captcha(monkeypatch):
    monkeypatch.setattr(web_bridge, "_find_browser", lambda: (object(), "http://127.0.0.1:9237"))
    monkeypatch.setattr(web_bridge, "_page_hint", lambda browser: "https://www.zhipin.com/captcha/show")

    assert web_bridge._risk_state()["type"] == "verification"


def test_risk_state_detects_login_page(monkeypatch):
    monkeypatch.setattr(web_bridge, "_find_browser", lambda: (object(), "http://127.0.0.1:9237"))
    monkeypatch.setattr(
        web_bridge, "_page_hint", lambda browser: "https://www.zhipin.com/web/passport/login"
    )

    risk = web_bridge._risk_state()

    assert risk["active"] is True
    assert risk["type"] == "login"


def test_risk_state_normal_page_is_quiet(monkeypatch):
    monkeypatch.setattr(web_bridge, "_find_browser", lambda: (object(), "http://127.0.0.1:9237"))
    monkeypatch.setattr(
        web_bridge,
        "_page_hint",
        lambda browser: "https://www.zhipin.com/web/chat/recommend",
    )

    assert web_bridge._risk_state()["active"] is False


def test_simple_mode_does_not_overwrite_jd(tmp_path, monkeypatch):
    """简易模式不展示 JD，就不能借"保存配置"把 AI 模式的岗位要求覆盖掉。"""
    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)

    web_bridge._save_from_console(
        {"mode": "simple", "requirements": "简易模式下的临时文本", "skills": ["Python"]}
    )

    saved = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    assert saved["job_requirements"] == "必须会 Python"


def test_start_run_marks_simple_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))
    (tmp_path / "data").mkdir(exist_ok=True)
    started = {}

    class FakeThread:
        def __init__(self, target, args, daemon):
            started["args"] = args

        def start(self):
            started["started"] = True

    monkeypatch.setattr(web_bridge.threading, "Thread", FakeThread)
    state = web_bridge._RunState()

    result = web_bridge._start_run(
        state, {"limit": 1, "demo": True, "config": {"mode": "simple", "skills": ["Python"]}}
    )

    assert result["mode"] == "simple"
    assert state.snapshot()["mode"] == "simple"
    assert started["args"][3] == "simple"


def test_start_run_defaults_to_ai_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))
    (tmp_path / "data").mkdir(exist_ok=True)

    class FakeThread:
        def __init__(self, target, args, daemon):
            pass

        def start(self):
            pass

    monkeypatch.setattr(web_bridge.threading, "Thread", FakeThread)
    state = web_bridge._RunState()

    result = web_bridge._start_run(state, {"limit": 1, "demo": True})

    assert result["mode"] == "ai"


def _run_demo_worker(tmp_path, monkeypatch, mode, limit=1):
    root = _prepare_root(tmp_path)
    (root / "data").mkdir()
    monkeypatch.setattr(web_bridge, "ROOT", root)
    # REVIEW 会真的等 3 秒；这里直接放行，只验证审核表行为。
    monkeypatch.setattr(
        web_bridge._ReviewGate, "wait", lambda self, record, timeout: "continue"
    )
    state = web_bridge._RunState()
    state.running = True

    web_bridge._run_worker(state, limit, demo=True, mode=mode)

    return root, state


def test_simple_mode_skips_review_queue(tmp_path, monkeypatch):
    root, state = _run_demo_worker(tmp_path, monkeypatch, "simple")

    assert state.done == 1
    assert not (root / "data" / "demo_review_queue.csv").exists()
    assert (root / "data" / "demo_screening_log.csv").exists()


def test_ai_mode_still_writes_review_queue(tmp_path, monkeypatch):
    root, state = _run_demo_worker(tmp_path, monkeypatch, "ai")

    assert state.done == 1
    assert (root / "data" / "demo_review_queue.csv").exists()


def test_simple_mode_drops_require_ai():
    """简易模式没有 AI 参与，不能再要求"必须等到 AI 结论"，否则永远发不出去。"""
    from resume_assistant.detail_screening import AutoGreet, DetailScreeningConfig

    original = DetailScreeningConfig(
        auto_greet=AutoGreet(enabled=True, require_ai=True)
    )

    simple = web_bridge._apply_mode_to_greet_policy("simple", original)
    ai = web_bridge._apply_mode_to_greet_policy("ai", original)

    assert simple.auto_greet.require_ai is False
    assert ai.auto_greet.require_ai is True
    # 不能就地改原配置：AI 模式还要靠它挡着。
    assert original.auto_greet.require_ai is True


def test_simple_mode_keeps_enabled_switch():
    """跳过 require_ai 不等于强行发送：总开关关着时仍然不发。"""
    from resume_assistant.detail_screening import AutoGreet, DetailScreeningConfig

    original = DetailScreeningConfig(
        auto_greet=AutoGreet(enabled=False, require_ai=True)
    )

    resolved = web_bridge._apply_mode_to_greet_policy("simple", original)

    assert resolved.auto_greet.enabled is False
    assert resolved.auto_greet.require_ai is False


def test_load_more_returns_true_when_adapter_scrolls():
    class Adapter:
        def __init__(self):
            self.calls = 0

        def load_more(self):
            self.calls += 1
            return True

    adapter = Adapter()

    assert web_bridge._load_more(adapter) is True
    assert adapter.calls == 1


def test_load_more_without_support_returns_false():
    assert web_bridge._load_more(object()) is False


def test_load_more_swallows_adapter_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()

    class Broken:
        def load_more(self):
            raise RuntimeError("列表没有滚动区域")

    assert web_bridge._load_more(Broken()) is False


def test_notify_is_silent_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr(web_bridge.desktop_notify, "notify", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(web_bridge, "_NOTIFY_ENABLED", False)

    web_bridge._notify("标题", "内容")

    assert calls == []


def test_notify_sends_when_enabled(monkeypatch):
    calls = []
    monkeypatch.setattr(
        web_bridge.desktop_notify, "notify", lambda *a, **k: calls.append(a)
    )
    monkeypatch.setattr(web_bridge, "_NOTIFY_ENABLED", True)

    web_bridge._notify("标题", "内容")

    assert calls and calls[0][0] == "标题"


def test_save_console_config_writes_skip_colleague(tmp_path, monkeypatch):
    """控制条上的「跳过同事沟通过」也要落盘。"""
    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)

    web_bridge._save_from_console({"skipColleague": False, "skills": ["Python"]})

    saved = json.loads((root / "config" / "prefilter.json").read_text(encoding="utf-8"))
    assert saved["skip_colleague_contacted"] is False


def test_ai_mode_without_consumer_stops_after_limit(tmp_path, monkeypatch):
    """AI 模式没接消费者时永远发不出招呼，必须按「看 N 个人」收敛。

    否则每一批都发不满目标，脚本会一批批刷新列表，一直刷到刷新上限。
    """
    root = _prepare_root(tmp_path)
    (root / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(web_bridge, "ROOT", root)
    monkeypatch.setattr(web_bridge, "_find_browser", lambda force=False: (object(), "http://x"))
    monkeypatch.setattr(web_bridge, "_ensure_recommend_page", lambda browser: None)

    calls = {"load_more": 0}

    class FakeAdapter:
        def __init__(self, browser):
            self.card = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def resume_dialog_count(self):
            return 0

        def visible_cards(self):
            return [CandidateCard(candidate_id=f"c{i}") for i in range(10)]

        def open_detail(self, card):
            self.card = card

        def read_detail(self):
            return CandidateDetail(candidate_id=self.card.candidate_id, skills="Python")

        def close_detail(self):
            pass

        def load_more(self, wait_seconds=1.8):
            calls["load_more"] += 1
            return True

    monkeypatch.setattr(web_bridge, "LiveBossAdapter", FakeAdapter)
    state = web_bridge._RunState()
    state.running = True

    web_bridge._run_worker(state, 3, demo=False, mode="ai")

    assert state.done == 3
    assert calls["load_more"] == 0  # 够了就直接结束，不再刷新列表


def test_save_school_tiers_from_page(tmp_path, monkeypatch):
    """页面「院校层次」下拉直接决定 school_gate，不用再手改配置文件。"""
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    web_bridge._save_from_console({"mode": "simple", "schoolTiers": ["985", "211", "QS200"]})
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )
    assert saved["school_gate"]["enabled"] is True
    assert saved["school_gate"]["tiers"] == ["985", "211", "QS200"]

    # 选「无」= 关掉门禁，但档位留着，下次打开不用重选。
    web_bridge._save_from_console({"mode": "simple", "schoolTiers": []})
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )
    assert saved["school_gate"]["enabled"] is False
    assert saved["school_gate"]["tiers"] == ["985", "211", "QS200"]


def test_config_payload_exposes_school_gate(tmp_path, monkeypatch):
    """页面刷新后要靠它回填勾选状态，缺了就会全部显示未选。"""
    monkeypatch.setattr(web_bridge, "ROOT", _prepare_root(tmp_path))

    payload = web_bridge._config_payload()
    saved = json.loads(
        (tmp_path / "config" / "detail_screening.json").read_text(encoding="utf-8")
    )

    # 页面只认这个字段，回传必须和文件里的 school_gate 一致。
    assert payload["school_gate"] == saved.get("school_gate", {})


def test_global_notice_uses_system_channel_only(monkeypatch):
    """旧 push_notice 调用名保留，但全局事件不能再进入站内弹窗队列。"""
    sent = []
    monkeypatch.setattr(web_bridge, "_NOTIFY_ENABLED", True)
    monkeypatch.setattr(
        web_bridge.desktop_notify, "notify", lambda *args: sent.append(args)
    )

    web_bridge.push_notice("warn", "需要处理", "请检查浏览器")

    assert sent == [("需要处理", "请检查浏览器")]
    assert web_bridge.notices_since(0) == {"ok": True, "last": 0, "notices": []}


def test_console_has_no_global_notice_popup_or_polling():
    """后台风险与任务通知只进系统通知；控制台不再轮询并绘制第二份弹窗。"""
    from pathlib import Path

    script = Path(__file__).parents[1] / "web" / "dist" / "console.js"
    source = script.read_text(encoding="utf-8")
    assert "showRiskNotice" not in source
    assert "showNotice" not in source
    assert "pollNotices" not in source
    assert "notice-stack" not in source
    assert "function toast(message)" in source


def test_boss_reload_uses_system_notification(monkeypatch):
    """刷新 BOSS 换批改成系统通知：控制台没开着时网页弹窗等于没提醒。"""
    from resume_assistant import web_bridge as wb

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(wb, "_notify", lambda title, message="": sent.append((title, message)))
    monkeypatch.setattr(
        wb, "push_notice",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该再弹网页通知")),
    )

    class FakeAdapter:
        _reload_count = 0
        max_reloads = 5

        def load_more(self):
            self._reload_count = 1
            return True

    assert wb._load_more(FakeAdapter()) is True
    assert sent and sent[0][0] == "已刷新 BOSS 页面换一批"
    assert "第 1/5 次" in sent[0][1]


def test_is_busy_without_state_is_false(monkeypatch):
    """后台线程查「有没有在跑」时，状态还没建好也不能抛异常。"""
    from resume_assistant import web_bridge as wb

    monkeypatch.setattr(wb, "_RUN_STATE", None)
    monkeypatch.setattr(wb, "_WECHAT_RUN", {"running": False})
    assert wb._is_busy() is False

    class FakeState:
        def snapshot(self):
            return {"running": True}

    monkeypatch.setattr(wb, "_RUN_STATE", FakeState())
    assert wb._is_busy() is True


def test_boss_reload_pauses_the_run(monkeypatch):
    """刷新 BOSS 会重置页面上的筛选，检测到刷新就该停下来等人确认。"""
    from resume_assistant import web_bridge as wb

    monkeypatch.setattr(wb, "_notify", lambda *a, **k: None)

    class FakeState:
        def __init__(self):
            self.paused = False

        def set_paused(self, value):
            self.paused = value
            return True

    class FakeAdapter:
        _reload_count = 0
        max_reloads = 5

        def load_more(self):
            self._reload_count = 1
            return True

    state = FakeState()
    assert wb._load_more(FakeAdapter(), state) is True
    assert state.paused is True


def _wait_at_gate(state, timeout=5.0):
    """在后台线程里挂一个人到闸门上，模拟「界面正在等你点一下」。"""
    import threading

    class _Card:
        candidate_name = "张三"

    class _AI:
        reason = "拿不准"
        evidence = ["证据一"]
        missing = ["项目经历"]

    class _Record:
        candidate_id = "c-1"
        card = _Card()
        ai_result = _AI()

    thread = threading.Thread(target=lambda: state.review.wait(_Record(), timeout), daemon=True)
    thread.start()
    for _ in range(100):
        if state.review.snapshot().get("active"):
            break
        time.sleep(0.01)
    return thread


def test_review_gate_skip_keeps_the_round_running():
    """点「跳过此人」只放行这一位，不能顺手把整轮停了。"""
    from resume_assistant import web_bridge as wb

    state = wb._RunState()
    state.running = True
    thread = _wait_at_gate(state)

    assert wb._resolve_review(state, "continue") is True
    thread.join(2)

    assert state.stop_requested is False
    assert state.review.snapshot()["active"] is False


def test_review_gate_stop_stops_the_whole_round(monkeypatch):
    """点「停止本轮」必须真停整轮——只结束当前批次的话，按钮就是假的。"""
    from resume_assistant import web_bridge as wb

    monkeypatch.setattr(wb, "log_event", lambda *a, **k: None)

    state = wb._RunState()
    state.running = True
    thread = _wait_at_gate(state)

    assert wb._resolve_review(state, "stop") is True
    thread.join(2)

    assert state.stop_requested is True
    assert state.review.snapshot()["active"] is False


def test_review_gate_ignores_decision_when_nobody_is_waiting():
    """超时之后点一下不该有任何副作用，也不该把停止标记打上。"""
    from resume_assistant import web_bridge as wb

    state = wb._RunState()
    state.running = True

    assert wb._resolve_review(state, "stop") is False
    assert state.stop_requested is False


def test_open_job_only_allows_supported_platform_links():
    """这个接口会在用户的浏览器里导航，不能变成「打开任意链接」。"""
    from resume_assistant import web_bridge as wb

    bad = (
        "https://evil.com/x",
        "http://www.zhipin.com/job_detail/x.html",
        "https://zhipin.com.evil.com/x",
        "https://jobs.51job.com.evil.com/x",
        "https://notzhaopin.com/x",
        "https://liepin.com.evil.com/x",
        "https://www.zhipin.com/",
        "",
    )
    for url in bad:
        try:
            wb._open_in_job_seeker_browser(url)
        except ValueError:
            continue
        raise AssertionError(f"应当拒绝：{url!r}")


@pytest.mark.parametrize("url", [
    "https://www.zhipin.com/job_detail/fixture.html",
    "https://jobs.zhaopin.com/fixture.htm",
    "https://www.liepin.com/job/fixture.shtml",
    "https://jobs.51job.com/all/123456789.html",
])
def test_open_job_creates_a_separate_tab_for_each_platform(monkeypatch, url):
    from io import BytesIO

    from resume_assistant import live_boss, web_bridge as wb

    requests = []
    calls = []

    class BrowserEndpoint:
        def open(self, address, timeout):
            requests.append(address)
            return BytesIO(json.dumps({"webSocketDebuggerUrl": "ws://fixture/browser"}).encode())

    class BrowserSocket:
        def __init__(self, address):
            assert address == "ws://fixture/browser"

        def call(self, method, params):
            calls.append((method, params))
            return {"targetId": "original-page"} if method == "Target.createTarget" else {}

        def close(self):
            calls.append(("close", {}))

    monkeypatch.setattr(wb, "_LOOPBACK_OPENER", BrowserEndpoint())
    monkeypatch.setattr(live_boss, "_CdpWebSocket", BrowserSocket)

    assert wb._open_in_job_seeker_browser(url) == {"ok": True, "url": url}
    assert requests == [wb.JOB_SEEKER_ENDPOINT + "/json/version"]
    assert calls == [
        ("Target.createTarget", {"url": url}),
        ("Target.activateTarget", {"targetId": "original-page"}),
        ("close", {}),
    ]


def test_open_job_seeker_home_reports_when_browser_cannot_start(monkeypatch):
    """起不来就把原因带回去，别让页面以为已经打开了。"""
    from resume_assistant import web_bridge as wb

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [])
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: False)
    monkeypatch.setattr(wb, "_launch_job_seeker_browser", lambda url=None: False)

    result = wb._open_job_seeker_home()

    assert result["ok"] is False
    assert "launch_job_seeker" in result["error"]


def test_open_job_seeker_home_restores_a_page_in_a_background_browser(monkeypatch):
    """专用 Edge 只有后台 target 时，按选中的平台补开一个页面。"""
    from resume_assistant import live_boss, web_bridge as wb

    pages = []
    created = []
    calls = []

    def create_tab(url):
        created.append(url)
        pages.append({"id": str(len(pages)), "url": url, "webSocketDebuggerUrl": "ws://restored"})
        return True

    def unexpected_launch(url=None):
        raise AssertionError("后台浏览器还在，不应再次启动")

    class FakeCdp:
        def __init__(self, url):
            pass

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            pass

    monkeypatch.setattr(wb, "_deliver_state", lambda: {"running": False})
    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: list(pages))
    monkeypatch.setattr(wb, "_create_job_seeker_tab", create_tab)
    monkeypatch.setattr(wb, "_launch_job_seeker_browser", unexpected_launch)
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home(["boss", "zhilian"])

    assert result["ok"] is True
    assert result["started"] is False
    # 单选：只认第一个平台
    assert result["platforms"] == ["boss"]
    assert created == [wb.PLATFORM_HOME_URLS["boss"]]
    assert [page["url"] for page in pages] == created
    assert not any(method == "Page.navigate" for method, _ in calls)
    assert ("Page.bringToFront", {}) in calls


def test_open_job_seeker_home_launches_with_the_selected_platform(monkeypatch):
    """只选前程无忧时，浏览器首屏就该是前程，不该先冒出个 BOSS 首页。"""
    from resume_assistant import live_boss, web_bridge as wb

    launched: list[str | None] = []
    pages: list[dict] = []

    def fake_launch(url=None):
        launched.append(url)
        pages.append({"id": "1", "url": url, "webSocketDebuggerUrl": "ws://fresh"})
        return True

    class FakeCdp:
        def __init__(self, url):
            pass

        def call(self, method, params):
            return {}

        def close(self):
            pass

    monkeypatch.setattr(wb, "_deliver_state", lambda: {"running": False})
    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: list(pages))
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: False)
    monkeypatch.setattr(wb, "_launch_job_seeker_browser", fake_launch)
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home(["qiancheng"])

    assert result["ok"] is True
    assert launched == [wb.PLATFORM_HOME_URLS["qiancheng"]]
    assert result["started"] is True
    # 首屏已经是前程，不该再多开一个标签。
    assert result["reused"] == ["qiancheng"]
    assert result["opened"] == []


def test_open_job_seeker_home_closes_restored_foreign_tabs(monkeypatch):
    """强杀浏览器后 Edge 会恢复上次的标签：只选前程时，BOSS 那张要关掉。"""
    from resume_assistant import live_boss, web_bridge as wb

    pages: list[dict] = []
    closed: list[str] = []

    def fake_launch(url=None):
        # Edge 崩溃恢复会把上次的 BOSS 标签一起带回来，然后才轮到首屏那页。
        pages.append({"id": "boss1", "url": "https://login.zhipin.com/", "webSocketDebuggerUrl": "ws://boss"})
        pages.append({"id": "qc1", "url": url, "webSocketDebuggerUrl": "ws://qc"})
        return True

    def fake_close(target_id):
        closed.append(target_id)
        pages[:] = [item for item in pages if item["id"] != target_id]
        return True

    class FakeCdp:
        def __init__(self, url):
            pass

        def call(self, method, params):
            return {}

        def close(self):
            pass

    monkeypatch.setattr(wb, "_deliver_state", lambda: {"running": False})
    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: list(pages))
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: False)
    monkeypatch.setattr(wb, "_launch_job_seeker_browser", fake_launch)
    monkeypatch.setattr(wb, "_close_job_seeker_target", fake_close)
    monkeypatch.setattr(wb.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home(["qiancheng"])

    assert result["ok"] is True
    assert closed == ["boss1"]
    assert result["closed"] == 1
    assert [item["id"] for item in pages] == ["qc1"]


def test_open_job_seeker_home_reuses_the_geek_tab(monkeypatch):
    """已经停在求职页就只切前台——那张页可能正被投递脚本用着，不能导航走。"""
    from resume_assistant import live_boss, web_bridge as wb

    calls = []

    class FakeCdp:
        def __init__(self, url):
            calls.append(("open", url))

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            calls.append(("close", None))

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [
        {"webSocketDebuggerUrl": "ws://x", "url": "https://www.zhipin.com/web/geek/job"},
    ])
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home()

    assert result["ok"] is True
    assert result["started"] is False
    assert result["platforms"] == ["boss"]
    assert result["reused"] == ["boss"]
    assert result["opened"] == []
    assert result["url"] == "https://www.zhipin.com/web/geek/job"
    assert ("Page.bringToFront", {}) in calls
    assert not any(method == "Page.navigate" for method, _ in calls)


def test_open_job_seeker_home_navigates_a_foreign_tab(monkeypatch):
    """开着一个不是求职页的标签时，才导航过去。"""
    from resume_assistant import live_boss, web_bridge as wb

    calls = []

    class FakeCdp:
        def __init__(self, url):
            calls.append(("open", url))

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            pass

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [
        {"webSocketDebuggerUrl": "ws://x", "url": "about:blank"},
    ])
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home()

    assert result["ok"] is True
    assert result["moved"] == ["boss"]
    assert ("Page.navigate", {"url": wb.JOB_SEEKER_START_URL}) in calls


def test_open_job_seeker_home_navigates_instead_of_opening_another_tab(monkeypatch):
    """单选之后就地跳：从前程切到 BOSS 不新开标签，页面上始终只有一个招聘站。"""
    from resume_assistant import live_boss, web_bridge as wb

    created = []
    calls = []

    class FakeCdp:
        def __init__(self, url):
            calls.append(("open", url))

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            pass

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [
        {"id": "qc", "webSocketDebuggerUrl": "ws://qc", "url": "https://we.51job.com/pc/my/myjob"},
    ])
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: created.append(url) or True)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home("boss")

    assert result["ok"] is True
    assert result["moved"] == ["boss"]
    assert created == []
    assert ("Page.navigate", {"url": wb.JOB_SEEKER_START_URL}) in calls


def test_open_job_seeker_home_uses_only_the_first_platform(monkeypatch):
    """接口传了多个平台也只处理第一个，其余招聘站的标签收掉。"""
    from resume_assistant import live_boss, web_bridge as wb

    pages = [
        {"id": "boss", "webSocketDebuggerUrl": "ws://boss", "url": "https://www.zhipin.com/web/geek/job"},
        {"id": "zl", "webSocketDebuggerUrl": "ws://zl", "url": "https://www.zhaopin.com/jobs"},
    ]
    closed = []

    class FakeCdp:
        def __init__(self, url):
            pass

        def call(self, method, params):
            pass

        def close(self):
            pass

    def fake_close(target_id):
        closed.append(target_id)
        pages[:] = [item for item in pages if item["id"] != target_id]
        return True

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: list(pages))
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: True)
    monkeypatch.setattr(wb, "_close_job_seeker_target", fake_close)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home(["zhilian", "liepin"])

    assert result["ok"] is True
    assert result["platforms"] == ["zhilian"]
    assert result["reused"] == ["zhilian"]
    assert closed == ["boss"]
    assert [item["id"] for item in pages] == ["zl"]


def test_open_job_seeker_home_moves_within_the_same_platform(monkeypatch):
    """BOSS 停在首页时，就地跳到求职页——同平台不需要多开一个标签。"""
    from resume_assistant import live_boss, web_bridge as wb

    created = []
    calls = []

    class FakeCdp:
        def __init__(self, url):
            calls.append(("open", url))

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            pass

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [
        {"webSocketDebuggerUrl": "ws://x", "url": "https://www.zhipin.com/chengdu/"},
    ])
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: created.append(url) or True)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home("boss")

    assert result["moved"] == ["boss"]
    assert created == []
    assert ("Page.navigate", {"url": wb.JOB_SEEKER_START_URL}) in calls


def test_open_job_seeker_home_follows_the_platform(monkeypatch):
    """选哪个平台就去哪个站：原来停在 BOSS 就就地跳过去，不留第二个标签。"""
    from resume_assistant import live_boss, web_bridge as wb

    calls = []
    created = []

    class FakeCdp:
        def __init__(self, url):
            calls.append(("open", url))

        def call(self, method, params):
            calls.append((method, params))

        def close(self):
            pass

    monkeypatch.setattr(wb, "_job_seeker_pages", lambda: [
        {"id": "xb", "webSocketDebuggerUrl": "ws://xb", "url": "https://www.zhipin.com/web/geek/job"},
    ])
    monkeypatch.setattr(live_boss, "_CdpWebSocket", FakeCdp)
    monkeypatch.setattr(wb, "_create_job_seeker_tab", lambda url: created.append(url) or True)
    monkeypatch.setattr(wb, "log_event", lambda level, message: None)

    result = wb._open_job_seeker_home("zhilian")

    assert result["platforms"] == ["zhilian"]
    assert result["url"] == "https://www.zhaopin.com/jobs/"
    assert result["moved"] == ["zhilian"]
    assert created == []
    assert ("Page.navigate", {"url": "https://www.zhaopin.com/jobs/"}) in calls


def test_open_job_seeker_home_rejects_unknown_platform(monkeypatch):
    """不认识的平台别乱跳，直接说清楚。"""
    from resume_assistant import web_bridge as wb

    result = wb._open_job_seeker_home("58tongcheng")

    assert result["ok"] is False
    assert "58tongcheng" in result["error"]


def test_open_job_seeker_home_refuses_while_delivering(monkeypatch):
    """投递跑着的时候切走，脚本手里的页面就没了。"""
    from resume_assistant import web_bridge as wb

    monkeypatch.setattr(wb, "_deliver_state", lambda: {"running": True})

    result = wb._open_job_seeker_home("boss")

    assert result["ok"] is False
    assert "正在跑" in result["error"]


def test_boss_counts_as_the_same_page_only_on_the_job_list():
    """留在 BOSS 首页不算「已经到了」，自动化要的是求职页。"""
    from resume_assistant import web_bridge as wb

    assert wb._on_platform("https://www.zhipin.com/web/geek/job", "boss") is True
    assert wb._on_platform("https://www.zhipin.com/chengdu/", "boss") is False
    # 其它平台没有自动化，同域名就算到了
    assert wb._on_platform("https://www.zhaopin.com/jobs", "zhilian") is True
    assert wb._on_platform("https://www.zhipin.com/web/geek/job", "zhilian") is False


def test_login_subdomain_counts_as_the_same_platform():
    """没登录时会被弹到 login.xxx.com，那也算这个平台的页面，不能再开一个。"""
    from resume_assistant import web_bridge as wb

    assert wb._on_platform("https://login.51job.com/login.php?lang=c", "qiancheng") is True
    assert wb._on_platform("https://passport.zhaopin.com/login", "zhilian") is True
    # BOSS 仍然要具体求职页，登录页只是「同一个站」，交给就地跳转处理
    assert wb._on_platform("https://login.zhipin.com/", "boss") is False
    assert wb._same_platform_host("https://login.zhipin.com/", "boss") is True
