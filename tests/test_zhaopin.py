"""智联页面的纯逻辑：薪资解析、链接拼装、城市码。

不碰浏览器——页面上的事在 tools/zhaopin.py 里，这里只测能被单测覆盖的部分。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import zhaopin  # noqa: E402
import deliver_run  # noqa: E402
from resume_assistant import deliver_config, job_store  # noqa: E402


def test_salary_band_reads_yuan_ranges():
    assert zhaopin.salary_band("6000-12000元") == (6.0, 12.0)
    assert zhaopin.salary_band("5000-7000元·13薪") == (5.0, 7.0)
    assert zhaopin.salary_band("9000-13000元") == (9.0, 13.0)


def test_salary_band_reads_wan_ranges():
    assert zhaopin.salary_band("1.2-2.4万") == (12.0, 24.0)
    assert zhaopin.salary_band("1-2万·15薪") == (10.0, 20.0)


def test_salary_band_ignores_hourly_and_negotiable():
    """按小时/天结算的跟月薪不是一个量纲，宁可放行也不要算错。"""
    assert zhaopin.salary_band("60-120元/时") is None
    assert zhaopin.salary_band("800-1000元/天") is None
    assert zhaopin.salary_band("面议") is None
    assert zhaopin.salary_band("") is None


def test_salary_matches_uses_intersection():
    band = (10.0, 15.0)

    assert zhaopin.salary_matches("6000-12000元", band) is True      # 6-12 和 10-15 有交集
    assert zhaopin.salary_matches("1-2万", band) is True             # 10-20 也沾边
    assert zhaopin.salary_matches("4000-6000元", band) is False      # 完全在下面
    assert zhaopin.salary_matches("2-3万", band) is False            # 完全在上面
    assert zhaopin.salary_matches("面议", band) is True              # 读不出来就放行


def test_build_url_carries_city_keyword_salary_and_degree():
    config = {
        "city": "北京",
        "salary_min_k": 10,
        "salary_max_k": 15,
        "degree": "203",  # 本科
    }

    url = zhaopin.build_url(config, "AI训练师")

    assert url.startswith("https://www.zhaopin.com/jobs/?")
    assert "jl=530" in url
    assert "kw=AI%E8%AE%AD%E7%BB%83%E5%B8%88" in url
    assert "sl=" not in url  # 高薪发展样本也要能进入本地判岗
    assert "el=4" in url
    assert "page=" not in url


def test_build_url_adds_page_number():
    url = zhaopin.build_url({"city": "北京"}, "AI", page=2)

    assert "page=2" in url


def test_build_url_skips_salary_when_one_end_missing():
    """只有下限（30K 以上）时 sl 拼不出区间，干脆不传，交给本地过滤。"""
    url = zhaopin.build_url({"city": "北京", "salary_min_k": 30, "salary_max_k": None}, "AI")

    assert "sl=" not in url


def test_build_url_rejects_unknown_city():
    with pytest.raises(RuntimeError, match="城市码"):
        zhaopin.build_url({"city": "拉萨"}, "AI")


def test_city_codes_cover_the_majors():
    for city in ("北京", "上海", "广州", "深圳", "成都", "杭州"):
        assert city in zhaopin.CITY_CODES


@pytest.fixture
def apply_steps(monkeypatch):
    """只替换页面交互，保留 apply_job 的真实执行顺序。"""
    monkeypatch.setattr(zhaopin, "open_card", lambda *args: {"ok": True})
    monkeypatch.setattr(zhaopin, "wait_detail", lambda *args: {"ready": True})
    monkeypatch.setattr(zhaopin, "click_apply", lambda *args: {"ok": True})
    monkeypatch.setattr(zhaopin, "wait_modal", lambda *args: True)
    monkeypatch.setattr(zhaopin, "confirm_apply", lambda *args: {"ok": True})
    monkeypatch.setattr(zhaopin, "wait_applied", lambda *args, **kwargs: {"applied": False})
    monkeypatch.setattr(zhaopin, "dismiss_success", lambda *args: {"ok": True})


@pytest.mark.parametrize("has_modal", [True, False])
def test_apply_job_without_receipt_retains_unknown_submission(apply_steps, monkeypatch, has_modal):
    monkeypatch.setattr(zhaopin, "wait_modal", lambda *args: has_modal)
    result = zhaopin.apply_job("ws://fixture", 0, "质检")
    assert result["unverified"] and not result["ok"]
    assert not result.get("applied")


@pytest.mark.parametrize("step", ["click_apply", "confirm_apply", "wait_applied"])
def test_apply_job_connection_loss_after_send_action_is_unverified(apply_steps, monkeypatch, step):
    def disconnect(*args, **kwargs):
        raise OSError("connection closed after request")

    monkeypatch.setattr(zhaopin, step, disconnect)
    result = zhaopin.apply_job("ws://fixture", 0, "质检")
    assert result["unverified"] and not result.get("applied")


@pytest.mark.parametrize("click", [zhaopin.click_apply, zhaopin.confirm_apply])
def test_click_without_return_value_is_unverified(monkeypatch, click):
    monkeypatch.setattr(zhaopin.seeker, "evaluate", lambda *args: None)
    assert click("ws://fixture")["unverified"]


def test_apply_job_known_failure_does_not_claim_unknown_submission(apply_steps, monkeypatch):
    monkeypatch.setattr(zhaopin, "click_apply", lambda *args: {"ok": False, "error": "没有投递按钮"})
    result = zhaopin.apply_job("ws://fixture", 0, "质检")
    assert not result["ok"] and not result.get("unverified")


@pytest.mark.parametrize("has_modal", [True, False])
def test_apply_job_keeps_confirmed_success(apply_steps, monkeypatch, has_modal):
    monkeypatch.setattr(zhaopin, "wait_modal", lambda *args: has_modal)
    monkeypatch.setattr(zhaopin, "wait_applied", lambda *args, **kwargs: {"applied": True})
    result = zhaopin.apply_job("ws://fixture", 0, "质检")
    assert result["ok"] and result["applied"] and not result.get("unverified")


def test_unknown_zhaopin_submission_stops_run_and_prevents_repeat(tmp_path, monkeypatch):
    config = deliver_config.normalize({
        "platform": "zhilian", "city": "北京", "directions": ["质检"],
        "auto_send_levels": ["PERFECT"], "batch_limit": 5, "per_run_send_limit": 1,
    })
    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_run, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(deliver_run, "STOP_PATH", tmp_path / "stop.flag")
    monkeypatch.setattr(deliver_run, "PACING_ENABLED", False)
    monkeypatch.setattr(deliver_run, "log_event", lambda *args: None)
    monkeypatch.setattr(deliver_config, "load", lambda *args: config)
    monkeypatch.setattr(deliver_run.seeker, "list_pages", lambda *args: [{
        "url": "https://www.zhaopin.com/jobs/", "webSocketDebuggerUrl": "ws://fixture",
    }])
    cards = [{"job_id": job_id, "title": "质检", "company": "测试公司", "jd_text": "按规则复核"}
             for job_id in ("first-job", "second-job")]
    monkeypatch.setattr(zhaopin, "navigate", lambda *args: {"ok": True, "jobs": cards})
    judged = []

    def judge(root, job):
        judged.append(job["job_id"])
        return {"status": "judged", "job": job,
                "verdict": {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False}}

    monkeypatch.setattr(deliver_run.job_tasks, "create", judge)
    attempts = []

    def submit(*args):
        attempts.append(args)
        return {"ok": False, "unverified": True, "state": "点了投递但没看到回执"}

    monkeypatch.setattr(zhaopin, "apply_job", submit)
    assert deliver_run._run_zhaopin(10, 30, True, 5, None, None) == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert not state["running"] and state["sent"] == 0 and state["unverified"] == 1
    assert "待核实" in state["summary"] and "已停止" in state["error"]
    assert judged == ["first-job"] and len(attempts) == 1
    assert job_store.get(tmp_path, "first-job")["contact_status"] == "unverified"
    assert not job_store.reserve_contact(tmp_path, "first-job")
