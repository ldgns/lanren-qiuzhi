"""猎聘和前程无忧投递链路的模拟回归，不访问真实网站或账号。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))

import deliver_run  # noqa: E402
import build_green  # noqa: E402
import liepin  # noqa: E402
import qiancheng  # noqa: E402
from resume_assistant import deliver_config, job_store  # noqa: E402


def _setup_simulated_run(monkeypatch, tmp_path, platform, cards, detail, verdict, action_result=None):
    config = {
        "platform": platform,
        "platforms": [platform],
        "city": "测试城市",
        "directions": ["质检"],
        "keywords": ["质检"],
        "salary_min_k": None,
        "salary_max_k": None,
        "salary_tolerance": 0,
        "batch_limit": 1,
        "auto_send_levels": [],
    }
    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_run, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(deliver_run, "STOP_PATH", tmp_path / "stop.flag")
    monkeypatch.setattr(deliver_run, "PACING_ENABLED", False)
    monkeypatch.setattr(deliver_run, "log_event", lambda *args: None)
    monkeypatch.setattr(deliver_config, "load", lambda *_: config)
    host = "www.liepin.com" if platform == "liepin" else "we.51job.com"
    monkeypatch.setattr(deliver_run.seeker, "list_pages", lambda *_: [{
        "url": f"https://{host}/", "webSocketDebuggerUrl": "ws://fixture",
    }])
    monkeypatch.setattr(deliver_run.seeker, "evaluate", lambda *_: "")
    created = []

    def create(_root, job):
        created.append(job)
        return {"status": "waiting", "task_id": 1, "job": job}

    monkeypatch.setattr(deliver_run.job_tasks, "create", create)
    monkeypatch.setattr(deliver_run, "wait_verdict", lambda *_: {"status": "judged", "verdict": verdict})
    monkeypatch.setattr(job_store, "get", lambda *_: {"status": "queued", "contact_status": "pending"})
    monkeypatch.setattr(job_store, "reserve_contact", lambda *_: True)
    contacts = []
    monkeypatch.setattr(job_store, "record_contact", lambda *a, **k: contacts.append((a, k)))
    monkeypatch.setattr(job_store, "update_fields", lambda *a, **k: None)

    if platform == "liepin":
        card_set = [{
            "job_id": str(i + 1), "job_url": f"https://www.liepin.com/job/{i + 1}.shtml",
            "title": "数据质检", "company": "示例公司", "salary": item.get("salary", "9-11K"), "city": "测试城市",
        } for i, item in enumerate(cards)]
        monkeypatch.setattr(liepin, "navigate", lambda *_: {"ok": True, "jobs": card_set})
        monkeypatch.setattr(liepin, "ensure_city", lambda *_: {"ok": True, "url": "https://www.liepin.com/zhaopin/?city=280020&dq=280020"})
        monkeypatch.setattr(liepin, "city_params", lambda *_: {"city": "280020", "dq": "280020"})
        monkeypatch.setattr(liepin, "read_cards", lambda *_: {"ok": True, "jobs": card_set})
        monkeypatch.setattr(liepin, "salary_matches", lambda *_: True)
        monkeypatch.setattr(liepin, "open_job", lambda *_: detail)
        action_calls = []
        monkeypatch.setattr(liepin, "greet", lambda *_: action_calls.append("greet") or (action_result or {"ok": True, "confirmed": True}))
        monkeypatch.setattr(liepin, "close_chat", lambda *_: None)
    else:
        card_set = [{
            "job_id": str(i + 1), "title": "数据质检", "company": "示例公司",
            "salary": item.get("salary", "9-11K"), "area": "测试城市示例区",
        } for i, item in enumerate(cards)]
        monkeypatch.setattr(qiancheng, "navigate", lambda *_: {
            "ok": True, "jobs": card_set, "current_page": 1, "total_pages": 1, "has_next": False,
        })
        monkeypatch.setattr(qiancheng, "salary_matches", lambda *_: True)
        monkeypatch.setattr(qiancheng, "open_job", lambda *_: detail)
        action_calls = []

        def apply_job(_ws, *, expected_job_id=None):
            assert expected_job_id == created[-1]["job_id"].split(":", 1)[1]
            action_calls.append("apply")
            return action_result or {"ok": True, "applied": True}

        monkeypatch.setattr(qiancheng, "apply_job", apply_job)

    return config, created, action_calls, contacts


def test_platform_search_urls_encode_query_and_page_state():
    liepin_query = parse_qs(urlparse(liepin.build_url("AI 质检", 2, {"city": "280020", "dq": "280020"})).query)
    assert liepin_query == {"key": ["AI 质检"], "currentPage": ["1"], "pageSize": ["40"],
                            "city": ["280020"], "dq": ["280020"]}
    qiancheng_query = parse_qs(urlparse(qiancheng.build_url("AI 质检", 2)).query)
    assert qiancheng_query == {"keyword": ["AI 质检"], "pageNum": ["2"]}
    assert qiancheng.job_url("12345") == "https://jobs.51job.com/all/12345.html"


def test_green_build_includes_both_platform_adapters():
    bundled = set(build_green.TOOLS_FILES)
    assert {"liepin.py", "qiancheng.py"} <= bundled
    assert all((PROJECT / "tools" / name).is_file() for name in ("liepin.py", "qiancheng.py"))


@pytest.mark.parametrize("salary, expected", [
    ("8-9千", (8.0, 9.0)),
    ("5千-1万", (5.0, 10.0)),
    ("5000-1万", (5.0, 10.0)),
    ("8-12000", (8.0, 12.0)),
    ("1万-12000", (10.0, 12.0)),
    ("8-12万/年", (80 / 12, 10.0)),
    ("8000-12000元", (8.0, 12.0)),
    ("面议", None),
    ("60-100元/时", None),
])
def test_qiancheng_salary_parser_handles_common_units(salary, expected):
    result = qiancheng.salary_band(salary)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_qiancheng_salary_filter_uses_monthly_equivalent_for_annual_salary():
    assert qiancheng.salary_matches("8-12万/年", (7.0, 11.0)) is True
    assert qiancheng.salary_matches("8-12万/年", (11.0, 15.0)) is False


def test_liepin_filter_mode_still_judges_jobs_without_chat_button(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "liepin", [{}],
        {"ok": True, "has_jd": True, "can_chat": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    assert deliver_run._run_liepin(1, 1, False, 1, None, None, []) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(created) == 1
    assert created[0]["job_id"] == "liepin:1"
    assert state["done"] == 1 and state["eligible"] == 1
    assert actions == []


def test_liepin_first_contact_review_blocks_greeting(monkeypatch, tmp_path):
    _config, _created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "liepin", [{}],
        {"ok": True, "has_jd": True, "can_chat": True, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": True},
    )
    assert deliver_run._run_liepin(1, 1, True, 1, None, None, ["PERFECT"]) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert actions == []
    assert state["sent"] == 0


def test_qiancheng_sends_only_when_selected_and_passed(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    assert deliver_run._run_qiancheng(1, 1, True, 1, None, None, ["PERFECT"]) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(created) == 1
    assert created[0]["job_id"] == "qiancheng:1"
    assert actions == ["apply"]
    assert state["sent"] == 1 and state["target_progress"] == 1


@pytest.mark.parametrize(("platform", "level", "selected", "should_send"), [
    ("liepin", "PERFECT", ["PERFECT"], True),
    ("liepin", "COMPREHENSIVE", ["COMPREHENSIVE"], True),
    ("liepin", "PERFECT", ["COMPREHENSIVE"], False),
    ("liepin", "COMPREHENSIVE", ["PERFECT"], False),
    ("qiancheng", "PERFECT", ["PERFECT"], True),
    ("qiancheng", "COMPREHENSIVE", ["COMPREHENSIVE"], True),
    ("qiancheng", "PERFECT", ["COMPREHENSIVE"], False),
    ("qiancheng", "COMPREHENSIVE", ["PERFECT"], False),
])
def test_new_platforms_respect_each_selected_send_level(
    monkeypatch, tmp_path, platform, level, selected, should_send,
):
    detail = {"ok": True, "has_jd": True, "jd_text": "按规则检查内容", "can_chat": True, "applied": False}
    _config, _created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, platform, [{}], detail,
        {"level": level, "decision": "PASS", "first_contact_requires_review": False},
    )
    runner = deliver_run._run_liepin if platform == "liepin" else deliver_run._run_qiancheng
    assert runner(1, 1, True, 1, None, None, selected) == 0
    assert len(actions) == int(should_send)


@pytest.mark.parametrize("target", [1, 2, 20])
def test_qiancheng_unverified_apply_occupies_target_and_does_not_try_next(monkeypatch, tmp_path, target):
    config, created, actions, contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}, {}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
        {"ok": False, "unverified": True, "error": "回执超时"},
    )
    config["batch_limit"] = target
    context = {"config": config, "analysis_id": "fixture-profile", "decision_version": "fixture-rules"}
    assert deliver_run._run_qiancheng(70, 1, True, target, None, context, ["PERFECT"]) == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(created) == 1
    assert actions == ["apply"]
    assert state["sent"] == 0 and state["unverified"] == 1
    assert state["target_progress"] == 1 and state["running"] is False
    assert "回执超时" in state["error"] and "本轮已停止" in state["error"]
    assert contacts and contacts[-1][0][2] == "unverified"
    progress = deliver_run.deliver_search_progress.SearchProgress.open(
        tmp_path, config, ["质检"], context, ["PERFECT"],
    )
    assert progress.resumed and progress.is_processed("1")
    assert progress.levels_for(0) == ["PERFECT"]


def test_qiancheng_page_without_target_city_continues_to_the_next_page(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    visits = []

    def navigate(_ws, url):
        page = int(parse_qs(urlparse(url).query).get("pageNum", ["1"])[0])
        visits.append(page)
        return {"ok": True, "has_next": page == 1, "total_pages": 2, "current_page": page, "jobs": [{
            "job_id": "foreign" if page == 1 else "local", "title": "数据质检", "company": "示例公司",
            "salary": "9-11K", "area": "其他城市" if page == 1 else "测试城市示例区",
        }]}

    monkeypatch.setattr(qiancheng, "navigate", navigate)
    assert deliver_run._run_qiancheng(70, 1, False, 1, None, None, []) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert visits == [1, 2]
    assert [job["job_id"] for job in created] == ["qiancheng:local"]
    assert state["done"] == 1 and state["eligible"] == 1
    assert actions == []


def test_qiancheng_reaches_a_target_city_job_after_the_old_two_page_limit(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    visits = []

    def navigate(_ws, url):
        page = int(parse_qs(urlparse(url).query).get("pageNum", ["1"])[0])
        visits.append(page)
        return {"ok": True, "current_page": page, "total_pages": 3, "has_next": page < 3, "jobs": [{
            "job_id": f"page-{page}", "title": "数据质检", "company": "示例公司", "salary": "9-11K",
            "area": "测试城市" if page == 3 else "其他城市",
        }]}

    monkeypatch.setattr(qiancheng, "navigate", navigate)
    assert deliver_run._run_qiancheng(70, 1, False, 1, None, None, []) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert visits == [1, 2, 3]
    assert [job["job_id"] for job in created] == ["qiancheng:page-3"]
    assert state["done"] == 1 and state["eligible"] == 1 and actions == []


def test_qiancheng_paging_still_obeys_the_seventy_judgement_limit(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "COMPREHENSIVE", "decision": "PASS", "first_contact_requires_review": False},
    )
    visits = []

    def navigate(_ws, url):
        page = int(parse_qs(urlparse(url).query).get("pageNum", ["1"])[0])
        visits.append(page)
        return {"ok": True, "current_page": page, "total_pages": 36, "has_next": page < 36, "jobs": [
            {"job_id": f"page-{page}-{index}", "title": "数据质检", "company": "示例公司", "salary": "9-11K", "area": "测试城市"}
            for index in range(10)
        ]}

    monkeypatch.setattr(qiancheng, "navigate", navigate)
    assert deliver_run._run_qiancheng(999, 1, True, 20, None, None, ["PERFECT"]) == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert visits == list(range(1, 8))
    assert len(created) == 70 and state["done"] == state["limit"] == 70
    assert state["sent"] == 0 and actions == []


def test_qiancheng_repeated_page_ids_stop_without_claiming_search_exhaustion(monkeypatch, tmp_path):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "UNFIT", "decision": "REJECT", "first_contact_requires_review": False},
    )
    visits = []

    def navigate(_ws, url):
        page = int(parse_qs(urlparse(url).query).get("pageNum", ["1"])[0])
        visits.append(page)
        return {"ok": True, "current_page": page, "total_pages": 36, "has_next": True, "jobs": [{
            "job_id": "same", "title": "数据质检", "company": "示例公司", "salary": "9-11K", "area": "测试城市",
        }]}

    monkeypatch.setattr(qiancheng, "navigate", navigate)
    assert deliver_run._run_qiancheng(70, 1, False, 20, None, None, []) == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert visits == [1, 2] and len(created) == 1
    assert "重复返回旧岗位" in state["error"] and state["running"] is False
    assert actions == []


@pytest.mark.parametrize("response,error", [
    ({"ok": False, "blocked": True, "jobs": [], "error": "需要安全验证"}, "需要安全验证"),
    ({"ok": False, "jobs": [], "error": "搜索页加载失败"}, "搜索页加载失败"),
    ({"ok": True, "jobs": [], "exhausted": False}, "未显示搜索耗尽"),
])
def test_qiancheng_failed_or_unconfirmed_empty_search_does_not_finish_as_exhausted(monkeypatch, tmp_path, response, error):
    _config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [], {}, {"level": "UNFIT", "decision": "REJECT"},
    )
    monkeypatch.setattr(qiancheng, "navigate", lambda *_args: response)
    assert deliver_run._run_qiancheng(70, 1, False, 20, None, None, []) == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert error in state["error"] and state["running"] is False
    assert created == [] and actions == []


def test_qiancheng_empty_raw_page_moves_to_the_next_keyword(monkeypatch, tmp_path):
    config, created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    config["directions"] = ["质检", "标注"]
    visits = []

    def navigate(_ws, url):
        query = parse_qs(urlparse(url).query)
        keyword = query["keyword"][0]
        page = int(query.get("pageNum", ["1"])[0])
        visits.append((keyword, page))
        return {"ok": True, "exhausted": keyword == "质检", "has_next": False, "jobs": [] if keyword == "质检" else [{
            "job_id": "next", "title": "数据标注", "company": "示例公司", "salary": "9-11K", "area": "测试城市",
        }]}

    monkeypatch.setattr(qiancheng, "navigate", navigate)
    assert deliver_run._run_qiancheng(70, 1, False, 1, None, None, []) == 0
    assert visits == [("质检", 1), ("标注", 1)]
    assert [job["job_id"] for job in created] == ["qiancheng:next"]
    assert actions == []


@pytest.mark.parametrize("failure", [
    {"ok": False, "identity_mismatch": True, "error": "岗位页面已变化，未点击投递"},
    {"ok": False, "unsupported_action": True, "action_label": "立即沟通", "error": "按钮是立即沟通，未执行正式投递"},
])
def test_qiancheng_wrong_current_job_or_action_stops_without_consuming_send_target(monkeypatch, tmp_path, failure):
    _config, created, calls, contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}, {}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
        failure,
    )
    assert deliver_run._run_qiancheng(70, 1, True, 20, None, None, ["PERFECT"]) == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(created) == 1 and calls == ["apply"]
    assert state["sent"] == 0 and state["unverified"] == 0 and state["target_progress"] == 0
    assert state["running"] is False and failure["error"] in state["error"]
    assert contacts[-1][0][2] == "pending"


@pytest.mark.parametrize("formal", [
    {"decision": "REVIEW"}, {"decision": "PASS", "is_major_company": True},
    {"decision": "PASS", "employment": {"is_major_client": True}},
])
def test_qiancheng_review_decision_never_submits(monkeypatch, tmp_path, formal):
    _config, _created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", **formal, "first_contact_requires_review": False},
    )
    assert deliver_run._run_qiancheng(1, 1, True, 1, None, None, ["PERFECT"]) == 0
    assert actions == []


def test_qiancheng_manual_review_flag_never_submits(monkeypatch, tmp_path):
    _config, _created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": True},
    )
    assert deliver_run._run_qiancheng(1, 1, True, 1, None, None, ["PERFECT"]) == 0
    assert actions == []


def test_qiancheng_filter_mode_never_submits(monkeypatch, tmp_path):
    _config, _created, actions, _contacts = _setup_simulated_run(
        monkeypatch, tmp_path, "qiancheng", [{}],
        {"ok": True, "has_jd": True, "applied": False, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS", "first_contact_requires_review": False},
    )
    assert deliver_run._run_qiancheng(1, 1, False, 1, None, None, []) == 0
    assert actions == []


@pytest.mark.parametrize(("platform", "worker"), [
    ("liepin", "_run_liepin"),
    ("qiancheng", "_run_qiancheng"),
])
def test_main_run_dispatches_each_new_platform(monkeypatch, tmp_path, platform, worker):
    config = {"platform": platform, "platforms": [platform], "auto_send_levels": [], "batch_limit": 1}
    monkeypatch.setattr(deliver_run, "ROOT", tmp_path)
    monkeypatch.setattr(deliver_config, "load", lambda *_: config)
    other_workers = [name for name in ("_run_liepin", "_run_qiancheng") if name != worker]
    monkeypatch.setattr(deliver_run, worker, lambda *args: 17)
    for name in other_workers:
        monkeypatch.setattr(deliver_run, name, lambda *args: 23)
    assert deliver_run.run(1, 1, False) == 17


def test_qiancheng_apply_result_distinguishes_success_from_uncertain(monkeypatch):
    monkeypatch.setattr(qiancheng.time, "sleep", lambda *_: None)
    monkeypatch.setattr(qiancheng, "_call", lambda _ws, expression: (
        {"ok": True, "clicked": "立即投递"} if expression == qiancheng.APPLY_JS else
        {"url": "https://jobs.51job.com/applysuccess"} if "location.href" in expression else
        {"applied": False}
    ))
    result = qiancheng.apply_job("ws://fixture", timeout=0.02)
    assert result.get("applied") is True

    monkeypatch.setattr(qiancheng, "_call", lambda _ws, expression: (
        {"ok": True, "clicked": "立即投递"} if expression == qiancheng.APPLY_JS else
        {"url": "https://jobs.51job.com/all/123.html"} if "location.href" in expression else
        {"applied": False}
    ))
    result = qiancheng.apply_job("ws://fixture", timeout=0.02)
    assert result.get("unverified") is True and result["ok"] is False


@pytest.mark.parametrize(("url", "expected_id", "label", "should_click", "mismatch", "unsupported"), [
    ("https://jobs.51job.com/all/123.html", "123", "立即投递", True, False, False),
    ("https://jobs.51job.com/chengdu-jinniu/123.html?track=sample#detail", "123", "立即投递", True, False, False),
    ("https://jobs.51job.com/all/1234.html", "123", "立即投递", False, True, False),
    ("https://we.51job.com/pc/search", "123", "立即投递", False, True, False),
    ("https://example.test/all/123.html", "123", "立即投递", False, True, False),
    ("https://jobs.51job.com.evil.test/all/123.html", "123", "立即投递", False, True, False),
    ("https://jobs.51job.com/all/123.html", "123", "已投递", False, False, False),
    ("https://jobs.51job.com/all/456.html", "123", "已投递", False, True, False),
    ("https://jobs.51job.com/all/123.html", "123", "立即沟通", False, False, True),
    ("https://jobs.51job.com/all/123.html", "123", "申请职位", True, False, False),
    ("https://jobs.51job.com/all/123.html", "123", " ", False, False, True),
    # 兼容旧的无 expected_job_id 调用；正式执行器必须传平台原始编号。
    ("https://jobs.51job.com/all/123.html", None, "立即投递", True, False, False),
])
def test_qiancheng_click_and_identity_guard_share_one_dom_execution(
    monkeypatch, url, expected_id, label, should_click, mismatch, unsupported,
):
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js，跳过投递按钮脚本的受控 DOM 验证")
    dom_runs = []
    script = r"""
const vm = require('vm'); const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8')); let clicks = 0;
const button = {innerText:data.label, click:()=>{clicks++;}};
const result = vm.runInNewContext(data.script, {
  URL, JSON, location:{href:data.url}, document:{querySelector:()=>button}
});
process.stdout.write(JSON.stringify({reply:JSON.parse(result),clicks}));
"""

    def call(_ws, expression):
        process = subprocess.run([node, "-e", script],
                                 input=json.dumps({"script": expression, "url": url, "label": label}),
                                 capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        result = json.loads(process.stdout)
        dom_runs.append(result)
        return result["reply"]

    monkeypatch.setattr(qiancheng, "_call", call)
    result = qiancheng.apply_job("ws://fixture", timeout=0, expected_job_id=expected_id)
    assert len(dom_runs) == 1
    assert dom_runs[0]["clicks"] == int(should_click)
    assert bool(result.get("identity_mismatch")) == mismatch
    assert bool(result.get("unsupported_action")) == unsupported
    if mismatch:
        assert result["ok"] is False and "未点击投递" in result["error"]
    elif unsupported:
        assert result["ok"] is False and "未执行正式投递" in result["error"]
    elif should_click:
        assert result["unverified"] is True  # 模拟 DOM 只确认点击，不伪造平台成功回执。
    else:
        assert result["already"] is True


def test_qiancheng_empty_expected_id_never_reads_or_clicks_a_page(monkeypatch):
    def unexpected_call(*_args):
        pytest.fail("期望岗位编号为空时不应操作页面")

    monkeypatch.setattr(qiancheng, "_call", unexpected_call)
    result = qiancheng.apply_job("ws://fixture", expected_job_id="  ")
    assert result["identity_mismatch"] is True and "未点击投递" in result["error"]


@pytest.mark.parametrize("mode", ["stale_then_loaded", "empty", "blocked", "loading"])
def test_qiancheng_navigation_waits_for_target_keyword_and_page(monkeypatch, mode):
    target_page = 2 if mode == "stale_then_loaded" else 1
    requested = qiancheng.build_url("内容评测", target_page)
    navigation_calls = []

    class FakeCdp:
        def call(self, method, params):
            navigation_calls.append((method, params))

        def close(self):
            pass

    valid = {"ok": True, "url": qiancheng.build_url("内容评测"), "keyword": "内容评测", "current_page": target_page,
             "ready_state": "complete", "jobs": [{"job_id": "new"}], "has_next": False}
    if mode == "stale_then_loaded":
        first = {**valid, "current_page": 1, "has_next": True, "jobs": [{"job_id": "first"}]}
        replies = [{**first, "keyword": "旧关键词"}, first,
                   {**valid, "jobs": first["jobs"]}, valid]
    elif mode == "empty":
        replies = [{**valid, "jobs": [], "exhausted": True}]
    elif mode == "blocked":
        replies = [{"ok": False, "blocked": True, "jobs": [], "error": "请完成安全验证"}]
    else:
        replies = [{**valid, "ok": False, "jobs": [], "exhausted": False}]
    reads = []

    def read(_ws):
        reply = replies[min(len(reads), len(replies) - 1)]
        reads.append(reply)
        return reply

    clock = iter(index / 100 for index in range(1000))
    monkeypatch.setattr(qiancheng.seeker, "_CdpWebSocket", lambda _ws: FakeCdp())
    monkeypatch.setattr(qiancheng, "read_cards", read)
    clicks = []
    monkeypatch.setattr(qiancheng, "_call", lambda _ws, script: clicks.append(script) or {"ok": True})
    monkeypatch.setattr(qiancheng.time, "time", lambda: next(clock))
    monkeypatch.setattr(qiancheng.time, "sleep", lambda *_args: None)
    result = qiancheng.navigate("ws://fixture", requested, timeout=0.1)
    assert navigation_calls == [("Page.navigate", {"url": qiancheng.build_url("内容评测")})]
    if mode == "stale_then_loaded":
        assert len(reads) == 4 and result == valid and len(clicks) == 1
        assert "const expectedPage = 1;" in clicks[0]
    elif mode == "empty":
        assert result["ok"] and result["exhausted"] and not result["jobs"]
    elif mode == "blocked":
        assert result["blocked"] and "安全验证" in result["error"]
    else:
        assert not result["ok"] and "第 1 页已加载" in result["error"]
        assert not result.get("exhausted")


@pytest.mark.parametrize("mode", [
    "first_loading", "persistent_loading", "page_loading", "recovers_while_waiting", "recovers_at_timeout", "normal",
    "blocked", "empty", "wrong_host", "wrong_url_keyword", "wrong_input_keyword",
    "js_error", "missing_next", "repeated_ids",
])
def test_qiancheng_search_reloads_only_confirmed_loading_once(monkeypatch, mode):
    target_page = 3 if mode in {"page_loading", "normal", "missing_next", "repeated_ids"} else 1
    search_url = qiancheng.build_url("LLM评测")
    navigations, clicks, reads = [], [], []
    state = {"page": 1, "now": 0.0}

    class FakeCdp:
        def call(self, method, params):
            navigations.append((method, params))
            state["page"] = 1

        def close(self):
            pass

    def read(_ws):
        page = state["page"]
        reads.append((len(navigations), page))
        valid = {"ok": True, "url": search_url, "keyword": "LLM评测", "current_page": page,
                 "ready_state": "complete", "jobs": [{"job_id": f"page-{page}"}], "has_next": page < 3}
        loading = {**valid, "ok": False, "keyword": "", "jobs": [], "loading": True}
        if mode == "js_error":
            raise RuntimeError("TypeError: undefined is not a function")
        if mode == "persistent_loading" or (len(navigations) == 1 and (
            mode == "first_loading" or mode == "page_loading" and page == 2
        )):
            return loading
        if mode == "recovers_while_waiting" and len(reads) == 1:
            return loading
        if mode == "recovers_at_timeout" and state["now"] < 1:
            return loading
        if mode == "blocked":
            return {**loading, "blocked": True, "error": "请完成安全验证"}
        if mode == "empty":
            return {**valid, "jobs": [], "exhausted": True, "has_next": False}
        if mode == "wrong_host":
            return {**loading, "url": "https://example.test/pc/search?keyword=LLM评测"}
        if mode == "wrong_url_keyword":
            return {**loading, "url": qiancheng.build_url("其他词")}
        if mode == "wrong_input_keyword":
            return {**loading, "keyword": "其他词"}
        if mode == "missing_next":
            return {**valid, "has_next": False}
        if mode == "repeated_ids":
            return {**valid, "jobs": [{"job_id": "same"}]}
        return valid

    def click(_ws, script):
        assert "const expectedKeyword = " + json.dumps("LLM评测") + ";" in script
        assert f"const expectedPage = {state['page']};" in script
        clicks.append((len(navigations), state["page"]))
        state["page"] += 1
        return {"ok": True}

    def sleep(seconds):
        state["now"] += seconds

    monkeypatch.setattr(qiancheng.seeker, "_CdpWebSocket", lambda _ws: FakeCdp())
    monkeypatch.setattr(qiancheng, "read_cards", read)
    monkeypatch.setattr(qiancheng, "_call", click)
    monkeypatch.setattr(qiancheng.time, "time", lambda: state["now"])
    monkeypatch.setattr(qiancheng.time, "sleep", sleep)
    if mode == "js_error":
        with pytest.raises(RuntimeError, match="TypeError"):
            qiancheng.navigate("ws://fixture", search_url, timeout=1)
        assert len(navigations) == len(reads) == 1 and not clicks
        return
    result = qiancheng.navigate("ws://fixture", qiancheng.build_url("LLM评测", target_page), timeout=1)
    reloads = mode in {"first_loading", "persistent_loading", "page_loading"}
    assert navigations == [("Page.navigate", {"url": search_url})] * (2 if reloads else 1)
    if mode in {"first_loading", "page_loading", "recovers_while_waiting", "recovers_at_timeout", "normal"}:
        assert result["ok"] and result["current_page"] == target_page
        assert result["jobs"] == [{"job_id": f"page-{target_page}"}]
    elif mode == "blocked":
        assert result["blocked"] and "安全验证" in result["error"]
    elif mode == "empty":
        assert result["ok"] and result["exhausted"] and not result["jobs"]
    else:
        assert not result["ok"] and not result.get("exhausted")
    if mode == "persistent_loading":
        assert result["retry_search_loading"] and len(reads) == 6
    if mode == "page_loading":
        assert clicks == [(1, 1), (2, 1), (2, 2)]  # 重载首屏后重新恢复第 3 页。
    elif mode == "normal":
        assert clicks == [(1, 1), (1, 2)]
    elif mode == "repeated_ids":
        assert clicks == [(1, 1)]
    else:
        assert not clicks


@pytest.mark.parametrize("body,blocked,exhausted,loading", [
    ("搜索页面\nLoading...\nLoading...", False, False, True),
    ("请先登录\nLoading...", True, False, False),
    ("请完成安全验证\nLoading...", True, False, False),
    ("访问异常\nLoading...", True, False, False),
    ("暂无搜索结果\nLoading...", False, True, False),
    ("未识别的页面", False, False, False),
])
def test_qiancheng_cards_identify_loading_without_overriding_terminal_states(body, blocked, exhausted, loading):
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js")
    script = r"""
const fs = require('fs'); const vm = require('vm');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
const result = vm.runInNewContext(data.code, {URL, JSON,
  location:{href:'https://we.51job.com/pc/search?keyword=test'},
  document:{body:{innerText:data.body},readyState:'complete',querySelectorAll:()=>[],
    querySelector:(selector)=>selector==='#keywordInput'?{value:''}:null}
});
process.stdout.write(result);
"""
    process = subprocess.run([node, "-e", script], input=json.dumps({"code": qiancheng.CARDS_JS, "body": body}),
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
    result = json.loads(process.stdout)
    assert (result["blocked"], result["exhausted"], result["loading"]) == (blocked, exhausted, loading)
    assert result["ok"] is exhausted and result["jobs"] == []


def test_qiancheng_cards_allow_body_to_be_absent_during_navigation():
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js")
    script = r"""
const fs = require('fs'); const vm = require('vm');
const code = fs.readFileSync(0, 'utf8');
const result = vm.runInNewContext(code, {URL, JSON,
  location:{href:'https://we.51job.com/pc/search?keyword=test'},
  document:{body:null,readyState:'loading',querySelectorAll:()=>[],querySelector:()=>null}
});
process.stdout.write(result);
"""
    process = subprocess.run([node, "-e", script], input=qiancheng.CARDS_JS,
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
    result = json.loads(process.stdout)
    assert not result["ok"] and not result["exhausted"] and result["ready_state"] == "loading"


@pytest.mark.parametrize("message,transient", [
    ("Execution context was destroyed.", True), ("Cannot find context with specified id", True),
    ("TypeError: undefined is not a function", False),
])
def test_qiancheng_search_retries_only_navigation_context_errors(monkeypatch, message, transient):
    valid = {"ok": True, "url": qiancheng.build_url("评测"), "keyword": "评测", "current_page": 1,
             "ready_state": "complete", "jobs": [{"job_id": "current"}], "has_next": False}
    calls = []

    def read(_ws):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(message)
        return valid

    monkeypatch.setattr(qiancheng, "read_cards", read)
    monkeypatch.setattr(qiancheng.time, "sleep", lambda *_args: None)
    if transient:
        assert qiancheng._wait_search_page("ws://fixture", "评测", 1, 1) == valid
        assert len(calls) == 2
    else:
        with pytest.raises(RuntimeError, match="TypeError"):
            qiancheng._wait_search_page("ws://fixture", "评测", 1, 1)
        assert len(calls) == 1


@pytest.mark.parametrize("mode", ["old_then_correct", "wrong_host", "old_only"])
def test_qiancheng_detail_waits_for_the_assigned_job_id(monkeypatch, mode):
    opened = []

    class FakeCdp:
        def call(self, method, params):
            opened.append((method, params))

        def close(self):
            pass

    correct = {"ok": True, "url": "https://jobs.51job.com/chengdu-jinniu/123.html", "has_jd": True,
               "jd_text": "当前岗位正文"}
    old = {**correct, "url": "https://jobs.51job.com/all/456.html", "jd_text": "之前岗位正文"}
    replies = [old, correct] if mode == "old_then_correct" else [
        {**correct, "url": "https://example.test/all/123.html"} if mode == "wrong_host" else old,
    ]
    reads = []

    def read(_ws, expression):
        assert expression == qiancheng.DETAIL_JS
        result = replies[min(len(reads), len(replies) - 1)]
        reads.append(result)
        return result

    clock = iter(index / 100 for index in range(1000))
    monkeypatch.setattr(qiancheng.seeker, "_CdpWebSocket", lambda _ws: FakeCdp())
    monkeypatch.setattr(qiancheng, "_call", read)
    monkeypatch.setattr(qiancheng.time, "time", lambda: next(clock))
    monkeypatch.setattr(qiancheng.time, "sleep", lambda *_args: None)
    result = qiancheng.open_job("ws://fixture", "123", timeout=0.1)
    assert opened == [("Page.navigate", {"url": "https://jobs.51job.com/all/123.html"})]
    if mode == "old_then_correct":
        assert result == correct and len(reads) == 2
    else:
        assert result["ok"] is False and "未能确认岗位 123" in result["error"]


@pytest.mark.parametrize("overrides,expected", [
    ({"company": "原有 DOM 公司"}, "原有 DOM 公司"),
    ({}, "示例软件有限公司"),
    ({"company": "  "}, "示例软件有限公司"),
    ({"page_title": "示例研发工程师招聘 | 测试城市 | 5千-1万 | 示例软件有限公司 | 前程无忧"}, "示例软件有限公司"),
    ({"page_title": "示例研发工程师招聘 | 测试城市 | 1-2万·13薪 | 示例软件有限公司 | 前程无忧"}, "示例软件有限公司"),
    ({"heading": "示例 | 研发工程师", "page_title":
      "示例 | 研发工程师招聘 | 测试城市 | 2-3.5万 | 示例软件有限公司 | 前程无忧"}, "示例软件有限公司"),
    ({"url": "https://jobs.51job.com.evil.test/all/12345.html"}, ""),
    ({"url": "https://we.51job.com/pc/search?keyword=example"}, ""),
    ({"url": "https://jobs.51job.com/pc/search"}, ""),
    ({"url": "https://jobs.51job.com/login", "page_title": "登录 | 前程无忧"}, ""),
    ({"heading": "职位已下线", "page_title": "职位已下线 | 前程无忧"}, ""),
    ({"heading": "示例研发工程师（职位已下线）", "page_title":
      "示例研发工程师（职位已下线）招聘 | 测试城市 | 2-3.5万 | 示例软件有限公司 | 前程无忧"}, ""),
    ({"page_title": "示例研发工程师招聘 | 测试城市 | 2-3.5万 | | 前程无忧"}, ""),
    ({"heading": "示例 | 研发工程师", "page_title": "示例 | 研发工程师招聘 | 测试城市 | 2-3.5万 | 前程无忧"}, ""),
    ({"page_title": "示例研发工程师招聘 | 测试城市 | 2-3.5万 | 示例软件有限公司 | 其他网站"}, ""),
    ({"page_title": "示例研发工程师招聘 | 测试城市 | 职位已过期 | 示例软件有限公司 | 前程无忧"}, ""),
    ({"heading": "其他职位"}, ""),
])
def test_qiancheng_detail_company_prefers_dom_then_validated_title(overrides, expected):
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js")
    data = {
        "code": qiancheng.DETAIL_JS, "url": "https://jobs.51job.com/all/12345.html", "company": None,
        "heading": "示例研发工程师",
        "page_title": "示例研发工程师招聘 | 测试城市 | 2-3.5万 | 示例软件有限公司 | 前程无忧",
        **overrides,
    }
    script = r"""
const fs = require('fs'); const vm = require('vm');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
const result = vm.runInNewContext(data.code, {URL, JSON,
  location:{href:data.url}, document:{title:data.page_title,body:{innerText:''},querySelectorAll:()=>[],
    querySelector:(selector)=>selector==='.cn h1, .job-title, h1'?{innerText:data.heading}:
      selector==='.cname, .company-name, [class*=companyName]' && data.company!==null?{innerText:data.company}:null}
});
process.stdout.write(result);
"""
    process = subprocess.run([node, "-e", script], input=json.dumps(data),
                             capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
    result = json.loads(process.stdout)
    assert result["company"] == expected
    assert result["title"] == data["heading"]


def test_liepin_greet_success_is_confirmed_only_by_chat_window(monkeypatch):
    monkeypatch.setattr(liepin.time, "sleep", lambda *_: None)
    monkeypatch.setattr(liepin, "_call", lambda _ws, expression: (
        {"ok": True} if expression == liepin.GREET_JS else
        {"ok": True, "confirmed": True, "text": "已发送招呼"}
    ))
    assert liepin.greet("ws://fixture", timeout=0.01)["confirmed"] is True

@pytest.mark.parametrize("platform", ["liepin", "qiancheng"])
@pytest.mark.parametrize("salary", ["8-12千", "24-36万/年"])
def test_matching_salary_above_floor_can_send(monkeypatch, tmp_path, platform, salary):
    config, created, actions, _ = _setup_simulated_run(monkeypatch, tmp_path, platform, [
        {"salary": "3-4千"}, {"salary": salary}, {"salary": "8-12千"}],
        {"ok": True, "can_chat": True, "has_jd": True, "jd_text": "按规则检查内容"},
        {"level": "PERFECT", "decision": "PASS"})
    config.update(salary_min_k=8, salary_max_k=14, auto_send_levels=["PERFECT"])
    run = deliver_run._run_liepin if platform == "liepin" else deliver_run._run_qiancheng
    assert run(3, 1, True, 1, None, None, ["PERFECT"]) == 0
    assert [job["job_id"] for job in created] == [f"{platform}:2"]
    assert len(actions) == 1
