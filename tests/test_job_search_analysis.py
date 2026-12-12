"""分析建议不得静默截词；提交出错后可用原租约修正重交。"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from resume_assistant import deliver_config
from resume_assistant.job_search_analysis import AnalysisStore

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))
from mcp_server import job_search_tools, make_job_search_dispatch


def analysis_result():
    return {
        "stage": "简历分析", "status": "等待用户确认",
        "resume_analysis": {"experience_evidence": [{
            "experience": "测试课程", "contribution": "按规则核对文本样本并记录问题。",
        }]},
        "directions": [{"direction": "文本评测", "source": "AI 推荐", "basis": "课程复核任务对应示例市场岗位。"}],
        "search_terms": ["文本评测"], "keywords": ["Rubric"],
        "sources": [{"url": "https://example.test/jobs"}],
    }


@pytest.fixture
def analysis_task(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "ai_screening_v3.md").write_text("Fixture rules", encoding="utf-8")
    store = AnalysisStore(tmp_path)
    analysis_id = store.start("fixture.txt", base64.b64encode(b"fictional resume").decode(), {})["analysis_id"]
    task = store.claim("fixture-worker", analysis_id)
    return store, analysis_id, task["lease_token"]


def set_words(result, field, words):
    if field == "directions":
        result[field] = [{"direction": word, "source": "AI 推荐", "basis": "课程复核与示例岗位职责相关。"} for word in words]
    else:
        result[field] = words


@pytest.mark.parametrize(("field", "limit"), [
    ("directions", deliver_config.MAX_DIRECTION_LEN),
    ("search_terms", deliver_config.MAX_SEARCH_TERM_LEN),
    ("keywords", deliver_config.MAX_KEYWORD_LEN),
])
def test_word_at_limit_is_saved_without_truncation(analysis_task, field, limit):
    store, analysis_id, token = analysis_task
    result = analysis_result()
    word = "测" * limit
    set_words(result, field, [word])
    saved = store.submit(analysis_id, token, result)
    assert saved["status"] == "ready"
    assert saved["result"][field] == [word]


@pytest.mark.parametrize(("field", "limit"), [
    ("directions", deliver_config.MAX_DIRECTION_LEN),
    ("search_terms", deliver_config.MAX_SEARCH_TERM_LEN),
    ("keywords", deliver_config.MAX_KEYWORD_LEN),
])
def test_overlong_word_rejected_and_same_lease_can_resubmit(analysis_task, field, limit):
    store, analysis_id, token = analysis_task
    result = analysis_result()
    set_words(result, field, ["测" * (limit + 1)])
    dispatch = make_job_search_dispatch(store)
    args = {"analysis_id": analysis_id, "lease_token": token, "result": result}
    with closing(sqlite3.connect(store.path)) as db:
        before = db.execute("SELECT lease_token,lease_until FROM resume_analysis WHERE analysis_id=?", (analysis_id,)).fetchone()
    with pytest.raises(ValueError, match=f"最多 {limit} 字.*重新提交"):
        dispatch("submit_job_search_analysis", args, None)
    assert store.get(analysis_id)["status"] == "processing"
    assert store.get(analysis_id)["result"] is None
    with closing(sqlite3.connect(store.path)) as db:
        after = db.execute("SELECT lease_token,lease_until FROM resume_analysis WHERE analysis_id=?", (analysis_id,)).fetchone()
    assert after == before
    assert store.claim("different-worker", analysis_id) is None
    word = "测" * limit
    set_words(result, field, [word])
    saved = dispatch("submit_job_search_analysis", args, None)["analysis"]
    assert saved["status"] == "ready" and saved["result"][field] == [word]


@pytest.mark.parametrize(("field", "limit"), [
    ("directions", deliver_config.MAX_DIRECTIONS), ("search_terms", deliver_config.MAX_SEARCH_TERMS),
    ("keywords", deliver_config.MAX_KEYWORDS),
])
def test_unique_word_count_over_limit_is_rejected(analysis_task, field, limit):
    store, analysis_id, token = analysis_task
    result = analysis_result()
    words = [f"方向{i}" for i in range(limit + 1)]
    set_words(result, field, words)
    with pytest.raises(ValueError, match=f"最多 {limit} 个.*重新提交"):
        store.submit(analysis_id, token, result)
    assert store.get(analysis_id)["status"] == "processing"
    set_words(result, field, words[:limit])
    assert store.submit(analysis_id, token, result)["result"][field] == words[:limit]


@pytest.mark.parametrize("field", ["directions", "search_terms", "keywords"])
def test_whitespace_and_case_duplicates_keep_existing_behavior(analysis_task, field):
    store, analysis_id, token = analysis_task
    result = analysis_result()
    words = [" Python ", "PYTHON", "python"] * (deliver_config.MAX_KEYWORDS + 1)
    if field != "directions":
        words += ["", "   "]
    set_words(result, field, words)
    assert store.submit(analysis_id, token, result)["result"][field] == ["Python"]


def test_analysis_schema_publishes_shared_word_length_limits():
    schema = next(tool for tool in job_search_tools() if tool["name"] == "submit_job_search_analysis")["inputSchema"]
    fields = schema["properties"]["result"]["properties"]
    assert fields["directions"]["items"]["properties"]["direction"]["maxLength"] == deliver_config.MAX_DIRECTION_LEN
    assert fields["search_terms"]["items"]["maxLength"] == deliver_config.MAX_SEARCH_TERM_LEN
    assert fields["keywords"]["items"]["maxLength"] == deliver_config.MAX_KEYWORD_LEN
    assert fields["directions"]["maxItems"] == deliver_config.MAX_DIRECTIONS == 5
    assert fields["search_terms"]["maxItems"] == deliver_config.MAX_SEARCH_TERMS == 5
    assert fields["keywords"]["maxItems"] == deliver_config.MAX_KEYWORDS == 30


def test_user_confirmation_rejects_extra_search_terms_without_changing_saved_selection(analysis_task):
    store, analysis_id, token = analysis_task
    store.submit(analysis_id, token, analysis_result())
    accepted = store.confirm(analysis_id, {"directions": ["文本评测"], "search_terms": ["文本评测"], "keywords": ["Rubric"]})
    with pytest.raises(ValueError, match="最多保留 5 个方向和 5 个搜索词"):
        store.confirm(analysis_id, {"directions": ["文本评测"], "search_terms": [f"搜索词{i}" for i in range(6)],
                                    "keywords": ["Rubric"]})
    assert store.get(analysis_id)["config"] == accepted["config"]


def test_new_run_checks_an_old_confirmed_search_scope_before_starting(analysis_task, tmp_path):
    from resume_assistant import deliver_workflow

    store, analysis_id, token = analysis_task
    store.submit(analysis_id, token, analysis_result())
    selected = store.confirm(analysis_id, {"directions": ["文本评测"], "search_terms": ["文本评测"], "keywords": ["Rubric"]})["config"]
    selected["search_terms"] = [f"旧词{i}" for i in range(6)]
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE resume_analysis SET confirmed_config=? WHERE analysis_id=?", (json.dumps(selected), analysis_id))
    with pytest.raises(ValueError, match="最多保留 5 个方向和 5 个搜索词"):
        deliver_workflow.create_run(tmp_path, analysis_id, mode="delivery")


def test_new_job_search_stdio_starts_in_isolated_root(tmp_path):
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    script = tools_dir / "mcp_server.py"
    shutil.copyfile(PROJECT / "tools" / "mcp_server.py", script)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env["PYTHONPATH"] = os.pathsep.join([str(PROJECT / "src"), env.get("PYTHONPATH", "")])
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n"
    reply = subprocess.run([sys.executable, "-B", str(script), "--job-search"], input=request, text=True,
                           capture_output=True, encoding="utf-8", env=env, cwd=tmp_path, timeout=15, check=True)
    output = json.loads(reply.stdout)
    assert "error" not in output, output
    assert any(tool["name"] == "submit_job_search_analysis" for tool in output["result"]["tools"])
    assert (tmp_path / "data" / "job_search_analysis.sqlite3").exists()
