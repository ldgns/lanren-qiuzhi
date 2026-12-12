"""隔离数据库验证跨轮续搜、提示词更新及旧游标迁移。"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from resume_assistant import deliver_config, deliver_search_progress, deliver_workflow, job_store
from resume_assistant.job_search_analysis import AnalysisStore


@pytest.fixture
def search_scope():
    config = deliver_config.normalize({
        "platform": "boss", "city": "测试城市", "city_code": "TEST_CITY",
        "directions": ["内容评测", "数据质检"], "search_terms": ["文本评测", "数据质检"],
        "keywords": ["规则复核"], "salary_min_k": 8, "salary_max_k": 14,
        "work_schedule_preference": "双休", "auto_send_levels": ["PERFECT"],
    })
    context = {
        "analysis_id": "resume-a", "decision_version": "rules-before",
        "resume_analysis": {"experience": ["按规则核对文本并复核缺陷"]},
        "user_added_keywords": [], "config": config,
    }
    return config, ["文本评测", "数据质检"], context, ["PERFECT"]


def _start(root, scope):
    progress = deliver_search_progress.SearchProgress.open(root, *scope)
    progress.advance(1)
    progress.mark_processed("already-read", "COMPREHENSIVE")
    return progress


def _legacy_key(scope):
    # 更新前落库的格式，独立于新实现构造历史记录。
    config, queries, context, selected = scope
    material = {"analysis_id": context["analysis_id"], "decision_version": context["decision_version"],
                "queries": queries, "auto_send_levels": selected}
    for key in ("platform", "city", "city_code", "salary", "degree"):
        material[key] = config.get(key, "")
    for key in ("salary_min_k", "salary_max_k", "salary_tolerance"):
        material[key] = config.get(key)
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def _archive_as_legacy(root, scope, *, status="active", updated_at=100):
    progress = _start(root, scope)
    with closing(sqlite3.connect(job_store.db_path(root))) as db, db:
        db.execute("UPDATE deliver_search_progress SET session_key=?, status=?, updated_at=? WHERE session_key=?",
                   (_legacy_key(scope), status, updated_at, progress.session_key))
        db.execute("CREATE TABLE IF NOT EXISTS deliver_runs(context TEXT)")
        db.execute("INSERT INTO deliver_runs(context) VALUES(?)", (json.dumps(scope[2]),))
    return progress


def test_rule_text_and_run_target_do_not_reset_progress(tmp_path, search_scope):
    first = _start(tmp_path, search_scope)
    config, queries, context, selected = copy.deepcopy(search_scope)
    config.update(batch_limit=20, followup_enabled=True, followup_message="新的跟随话术")
    context.update(decision_version="rules-after", v3_prompt="精简后的规则",
                   company_review_rules="新的公司说明", jd_review_rules="新的条款说明")
    resumed = deliver_search_progress.SearchProgress.open(tmp_path, config, queries, context, selected)
    assert resumed.resumed and resumed.session_key == first.session_key
    assert resumed.term_index == 1 and resumed.is_processed("already-read")
    assert resumed.levels_for(1) == ["COMPREHENSIVE"]


@pytest.mark.parametrize("part,key,value", [
    (0, "city", "另一个城市"), (0, "city_code", "OTHER_CITY"),
    (0, "platform", "zhilian"), (0, "salary_min_k", 10),
    (0, "salary_max_k", 20), (0, "salary_tolerance", 2), (0, "degree", "202"),
    (0, "directions", ["数据分析"]), (0, "keywords", ["SQL"]),
    (0, "work_schedule_preference", "固定周末休息"),
    (2, "analysis_id", "another-resume"),
    (2, "resume_analysis", {"experience": ["独立编写数据清洗脚本"]}),
    (2, "user_added_keywords", ["SQL"]),
])
def test_changed_user_facts_or_conditions_start_fresh(tmp_path, search_scope, part, key, value):
    _start(tmp_path, search_scope)
    changed = copy.deepcopy(search_scope)
    changed[part][key] = value
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, *changed)
    assert not fresh.resumed and fresh.term_index == 0
    assert fresh.processed_job_ids == set() and fresh.levels_for(1) == []


@pytest.mark.parametrize("queries,selected", [
    (["数据质检", "文本评测"], ["PERFECT"]),
    (["文本评测", "新方向"], ["PERFECT"]),
    (["文本评测", "数据质检"], []),
    (["文本评测", "数据质检"], ["PERFECT", "COMPREHENSIVE"]),
])
def test_changed_query_order_or_send_levels_start_fresh(tmp_path, search_scope, queries, selected):
    _start(tmp_path, search_scope)
    config, _, context, _ = search_scope
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, config, queries, context, selected)
    assert not fresh.resumed and fresh.processed_job_ids == set()


def test_upgrade_migrates_matching_cursor_from_frozen_older_run(tmp_path, search_scope):
    _archive_as_legacy(tmp_path, search_scope)
    config, queries, context, selected = copy.deepcopy(search_scope)
    context["decision_version"] = "rules-after-cleanup"
    resumed = deliver_search_progress.SearchProgress.open(tmp_path, config, queries, context, selected)
    assert resumed.resumed and resumed.term_index == 1
    assert resumed.processed_job_ids == {"already-read"}
    assert resumed.levels_for(1) == ["COMPREHENSIVE"]
    resumed.mark_processed("new-job", "PERFECT")
    assert deliver_search_progress.SearchProgress.open(tmp_path, config, queries, context, selected).is_processed("new-job")


@pytest.mark.parametrize("change", ["resume", "keywords", "queries", "send_levels"])
def test_upgrade_does_not_migrate_a_different_scope(tmp_path, search_scope, change):
    _archive_as_legacy(tmp_path, search_scope)
    config, queries, context, selected = copy.deepcopy(search_scope)
    context["decision_version"] = "rules-after"
    if change == "resume":
        context["analysis_id"] = "different-resume"
    elif change == "keywords":
        config["keywords"] = ["SQL"]
    elif change == "queries":
        queries.reverse()
    else:
        selected = []
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, config, queries, context, selected)
    assert not fresh.resumed and not fresh.processed_job_ids


def test_completed_legacy_search_prevents_resurrecting_an_older_active_cursor(tmp_path, search_scope):
    _archive_as_legacy(tmp_path, search_scope, updated_at=100)
    second = copy.deepcopy(search_scope)
    second[2]["decision_version"] = "rules-second"
    _archive_as_legacy(tmp_path, second, status="completed", updated_at=200)
    current = copy.deepcopy(search_scope)
    current[2]["decision_version"] = "rules-current"
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, *current)
    assert not fresh.resumed and fresh.term_index == 0 and not fresh.processed_job_ids


def test_upgrade_skips_corrupt_history_and_state(tmp_path, search_scope):
    _archive_as_legacy(tmp_path, search_scope)
    with closing(sqlite3.connect(job_store.db_path(tmp_path))) as db, db:
        db.execute("INSERT INTO deliver_runs(context) VALUES(?)", ("broken json",))
        db.execute("UPDATE deliver_search_progress SET state='broken json'")
    current = copy.deepcopy(search_scope)
    current[2]["decision_version"] = "rules-current"
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, *current)
    assert not fresh.resumed and fresh.term_index == 0


def test_rule_upgrade_keeps_contacts_and_completed_search_restarts(tmp_path, search_scope):
    first = _start(tmp_path, search_scope)
    job_store.persist_missing_verdict(tmp_path, {"job_id": "sent-job", "title": "示例岗位"},
                                     {"level": "PERFECT", "reason": "职责有依据", "evidence": []})
    assert job_store.reserve_contact(tmp_path, "sent-job")
    job_store.record_contact(tmp_path, "sent-job", "contacted", confirmed_now=True)
    first.mark_complete()
    current = copy.deepcopy(search_scope)
    current[2]["decision_version"] = "rules-current"
    fresh = deliver_search_progress.SearchProgress.open(tmp_path, *current)
    assert not fresh.resumed and not fresh.processed_job_ids
    assert not job_store.reserve_contact(tmp_path, "sent-job")


def test_real_run_rule_versions_still_freeze_rules_without_resetting_search(tmp_path, monkeypatch, search_scope):
    config, queries, context, selected = search_scope
    prompts = tmp_path / "prompts"
    knowledge = prompts / "knowledge"
    knowledge.mkdir(parents=True)
    for filename, text in {
        "ai_screening_v3.md": "总纲\n{stage_reference}",
        "job_screening_rules.md": "判岗案例",
        "knowledge/job_evaluation.md": "逐岗要求",
        "knowledge/round_summary.md": "收尾要求",
        "knowledge/company_review.md": "公司要求",
        "knowledge/jd_review.md": "条款要求",
    }.items():
        (prompts / filename).write_text(text, encoding="utf-8")
    profile = {**context, "resume_filename": "resume.txt", "confirmed_config": config}
    monkeypatch.setattr(AnalysisStore, "get_confirmed_profile", lambda *args, **kwargs: copy.deepcopy(profile))
    monkeypatch.setattr(deliver_config, "load", lambda root: copy.deepcopy(config))
    old = deliver_workflow.create_run(tmp_path, context["analysis_id"], mode="delivery")
    scope = (old["context"]["config"], queries, old["context"], selected)
    _start(tmp_path, scope)
    deliver_workflow.finish_run(tmp_path, old["run_id"], "stopped")
    (knowledge / "job_evaluation.md").write_text("精简后的逐岗要求", encoding="utf-8")
    updated = deliver_workflow.create_run(tmp_path, context["analysis_id"], mode="delivery", summary_target=10)
    assert updated["context"]["decision_version"] != old["context"]["decision_version"]
    assert deliver_workflow.get_run(tmp_path, old["run_id"])["context"] == old["context"]
    resumed = deliver_search_progress.SearchProgress.open(tmp_path, updated["context"]["config"], queries,
                                                          updated["context"], selected)
    assert resumed.resumed and resumed.term_index == 1 and resumed.is_processed("already-read")
