"""重新上传简历时换新分析，保留岗位历史。"""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from contextlib import closing

import pytest

from resume_assistant import deliver_config, job_search_analysis, job_store, job_tasks


def _root(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "ai_screening_v3.md").write_text("# 测试用提示词", encoding="utf-8")
    return tmp_path


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _old_records(root):
    """造一份「上一轮留下来的」岗位和判断任务。"""
    job_store.upsert(root, {"job_id": "old-1", "platform": "boss", "title": "旧岗位"})
    job_tasks.create(root, {
        "job_id": "old-1", "title": "旧岗位", "company": "旧公司",
        "jd_text": "旧 JD", "directions": ["旧方向"], "keywords": ["旧词"],
    })


def test_first_upload_uses_content_fingerprint(tmp_path):
    store = job_search_analysis.AnalysisStore(_root(tmp_path))

    first = store.start("a.txt", _b64("简历甲"), {})

    assert first["status"] == "pending"
    assert "cleared" not in first
    with closing(sqlite3.connect(store.path)) as db:
        [fingerprint] = db.execute("SELECT fingerprint FROM resume_analysis").fetchone()
    assert fingerprint == hashlib.sha256("简历甲".encode("utf-8")).hexdigest()


def test_new_resume_replaces_analysis_and_preserves_application_history(tmp_path):
    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    first = store.start("a.txt", _b64("简历甲"), {})
    _old_records(root)
    assert job_store.reserve_contact(root, "old-1")
    job_store.record_contact(root, "old-1", "contacted", confirmed_now=True)
    old_job = job_store.update_fields(root, "old-1", {"status": "applied"})

    second = store.start("b.txt", _b64("简历乙"), {})

    assert second["analysis_id"] != first["analysis_id"]
    assert store.current_id() == second["analysis_id"]
    with pytest.raises(KeyError):
        store.get(first["analysis_id"])
    assert job_store.get(root, "old-1") == old_job
    assert old_job["contact_status"] == "contacted"
    assert old_job["application_confirmed"] == 1
    assert job_tasks.stats(root)["waiting"] == 1


def test_same_confirmed_resume_starts_fresh_without_old_directions(tmp_path):
    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    first = store.start("a.txt", _b64("简历甲"), {})
    task = store.claim("worker")
    store.submit(first["analysis_id"], task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认", "resume_analysis": {"skills": ["Python"], "experience": ["用脚本检查重复记录"]},
        "directions": [{"direction": "旧方向", "source": "AI 推荐", "basis": "已记录的经历与示例招聘来源中的旧方向职责相符。"}],
        "search_terms": ["旧方向"], "keywords": ["旧词"], "sources": [{"url": "https://example.test/"}],
    })
    confirmed = store.confirm(first["analysis_id"], {
        "directions": ["旧方向"], "keywords": ["旧词"], "combined_query": "旧搜索词", "salary_min_k": 10,
    })
    (root / "prompts" / "ai_screening_v3.md").write_text("# 新规则", encoding="utf-8")

    again = store.start("a.txt", _b64("简历甲"), confirmed["config"])

    assert again["analysis_id"] != first["analysis_id"]
    assert again["status"] == "pending" and again["result"] is None
    with pytest.raises(KeyError):
        store.get_confirmed_profile(first["analysis_id"])
    saved = deliver_config.load(root)
    assert saved["directions"] == saved["keywords"] == []
    assert saved["combined_query"] == "" and saved["salary_min_k"] == 10
    fresh = store.claim("worker")
    assert fresh["analysis_id"] == again["analysis_id"] and fresh["prompt"] == "# 新规则"
    assert fresh["preferences"]["preselected_directions"] == fresh["preferences"]["keywords"] == []


def test_replacement_invalidates_a_legacy_lease(tmp_path):
    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    encoded = _b64("简历甲")
    first = store.start("a.txt", encoded, {})
    analysis_id = first["analysis_id"]
    prompt_file = root / "prompts" / "ai_screening_v3.md"
    old_prompt = prompt_file.read_text(encoding="utf-8").encode("utf-8")
    old_fingerprint = hashlib.sha256(base64.b64decode(encoded) + b"\0" + old_prompt).hexdigest()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE resume_analysis SET fingerprint=?", (old_fingerprint,))

    task = store.claim("worker")
    prompt_file.write_text("# 新规则", encoding="utf-8")
    retry = store.start("a.txt", encoded, {})

    assert retry["analysis_id"] != analysis_id
    assert retry["status"] == "pending"
    with pytest.raises(ValueError):
        store.fail(analysis_id, task["lease_token"], "暂时无法联网")
    assert store.claim("worker")["prompt"] == "# 新规则"


def test_invalid_upload_preserves_existing_history(tmp_path):
    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    first = store.start("a.txt", _b64("简历甲"), {})
    _old_records(root)
    old_config = deliver_config.save(root, {"directions": ["旧方向"], "keywords": ["旧词"]})

    try:
        store.start("bad.docx", _b64("不是 Word 文件"), {})
    except ValueError as exc:
        assert "DOCX 无法读取" in str(exc)
    else:
        raise AssertionError("损坏的简历不应创建分析")

    assert store.get(first["analysis_id"]) == first
    assert deliver_config.load(root) == old_config
    assert job_store.stats(root)["total"] == 1
    assert job_tasks.stats(root)["waiting"] == 1


def test_reset_rolls_back_analysis_if_saving_search_settings_fails(tmp_path, monkeypatch):
    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    first = store.start("a.txt", _b64("简历甲"), {})
    old_config = deliver_config.save(root, {"directions": ["旧方向"], "keywords": ["旧词"]})

    def failed_save(root, settings):
        raise OSError("测试写入失败")

    monkeypatch.setattr(deliver_config, "save", failed_save)
    with pytest.raises(OSError, match="测试写入失败"):
        store.start("b.txt", _b64("简历乙"), {})

    assert store.current_id() == first["analysis_id"]
    assert deliver_config.load(root) == old_config


def test_get_confirmed_profile_returns_confirmed_context_only(tmp_path):
    store = job_search_analysis.AnalysisStore(_root(tmp_path))
    analysis_id = store.start("a.txt", _b64("简历正文"), {})["analysis_id"]
    task = store.claim("worker")
    profile = {"skills": ["Python"], "experience": ["用脚本检查重复记录"]}
    store.submit(analysis_id, task["lease_token"], {
        "stage": "简历分析", "status": "等待用户确认",
        "directions": [{"direction": "数据分析", "source": "AI 推荐", "basis": "Python 经历对应示例招聘页的数据整理职责。"}],
        "search_terms": ["数据分析"],
        "keywords": ["Python"], "resume_analysis": profile,
        "sources": [{"url": "https://example.test/"}],
    })

    try:
        store.get_confirmed_profile(analysis_id)
    except ValueError as exc:
        assert "先确认" in str(exc)
    else:
        raise AssertionError("待确认的简历画像不应提供给判岗任务")

    confirmed = store.confirm(analysis_id, {"directions": ["数据分析"], "keywords": ["Python"]})
    assert store.get_confirmed_profile(analysis_id) == {
        "analysis_id": analysis_id,
        "resume_filename": "a.txt",
        "resume_analysis": profile,
        "confirmed_config": confirmed["config"],
        "user_added_keywords": [],
    }


def test_job_store_clear_is_idempotent(tmp_path):
    root = _root(tmp_path)
    job_store.upsert(root, {"job_id": "j-1", "title": "一号"})
    job_store.upsert(root, {"job_id": "j-2", "title": "二号"})

    assert job_store.clear(root) == 2
    assert job_store.clear(root) == 0


def test_job_tasks_clear_removes_waiting_task(tmp_path):
    root = _root(tmp_path)
    job_tasks.create(root, {
        "job_id": "j-1", "title": "一号", "jd_text": "JD",
        "directions": ["方向"], "keywords": ["词"],
    })

    assert job_tasks.clear(root) == 1
    assert job_tasks.stats(root)["waiting"] == 0


def test_switching_resume_keeps_the_salary_settings(tmp_path):
    """换简历时保留已保存的薪资偏好。"""
    from resume_assistant import deliver_config

    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    deliver_config.save(root, {"salary_min_k": 10, "salary_max_k": 15, "salary_tolerance": 1})

    store.start("a.txt", _b64("简历甲"), {"salary_min_k": 10, "salary_max_k": 15})
    store.start("b.txt", _b64("简历乙"), {"salary_min_k": 10, "salary_max_k": 15})

    config = deliver_config.load(root)
    assert (config["salary_min_k"], config["salary_max_k"]) == (10, 15)
    assert config["salary_tolerance"] == 1


def test_switching_resume_does_not_reset_to_default_salary(tmp_path):
    """上传时不带薪资字段，也不能掉回默认值——要沿用已保存的配置。"""
    from resume_assistant import deliver_config

    root = _root(tmp_path)
    store = job_search_analysis.AnalysisStore(root)
    deliver_config.save(root, {"salary_min_k": 10, "salary_max_k": 15})

    store.start("a.txt", _b64("简历甲"), {})

    config = deliver_config.load(root)
    assert (config["salary_min_k"], config["salary_max_k"]) == (10, 15)
