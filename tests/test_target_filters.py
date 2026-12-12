"""三栏硬门禁：技能、专业、学历必须同时命中才打招呼。

栏内是「或」，栏与栏之间是「且」——只命中两处或一处都不放行。
"""
import json

from resume_assistant import web_bridge
from resume_assistant.detail_screening import (
    CandidateDetail,
    DetailScreeningConfig,
    ExtraFilter,
    TargetFilters,
)
from resume_assistant.local_evaluator import evaluate_detail_locally


def _config(**filters):
    return DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=filters.get("skills", ("Python",)),
            majors=filters.get("majors", ("数学", "计算机")),
            educations=filters.get("educations", ("本科", "硕士", "博士")),
        )
    )


def _detail(**kwargs):
    base = {"candidate_id": "c1", "education": "本科", "major": "数学与应用数学", "skills": "Python"}
    base.update(kwargs)
    return CandidateDetail(**base)


def test_all_three_columns_hit_passes():
    result = evaluate_detail_locally(_detail(), _config())

    assert result.decision == "PASS"
    assert "均命中" in result.reason


def test_missing_skill_is_rejected():
    result = evaluate_detail_locally(_detail(skills="Java"), _config())

    assert result.decision == "REJECT"
    assert any("技能未命中" in item for item in result.missing)


def test_missing_major_is_rejected():
    result = evaluate_detail_locally(_detail(major="物理学"), _config())

    assert result.decision == "REJECT"
    assert any("专业未命中" in item for item in result.missing)


def test_missing_education_is_rejected():
    result = evaluate_detail_locally(_detail(education="大专"), _config())

    assert result.decision == "REJECT"
    assert any("学历不符" in item for item in result.missing)


def test_unreadable_education_is_rejected():
    """读不到学历不等于符合：用户要求三栏都必须出现。"""
    result = evaluate_detail_locally(_detail(education=""), _config())

    assert result.decision == "REJECT"
    assert any("未读到" in item for item in result.missing)


def test_major_is_or_within_column():
    for major in ("数学与应用数学", "计算机科学与技术"):
        assert evaluate_detail_locally(_detail(major=major), _config()).decision == "PASS"


def test_education_is_or_within_column():
    for education in ("本科", "硕士", "博士"):
        assert evaluate_detail_locally(_detail(education=education), _config()).decision == "PASS"


def test_major_ignores_projects_when_education_empty():
    """专业只看教育经历：项目里写「数学建模」不算专业命中。"""
    detail = _detail(major="", projects="参与数学建模竞赛")

    result = evaluate_detail_locally(detail, _config())

    assert result.decision == "REJECT"
    assert any("专业未命中" in item for item in result.missing)


def test_empty_filters_keep_old_behaviour():
    """三栏都空时门禁不生效，仍走原来的 required_signals 逻辑。"""
    config = DetailScreeningConfig(required_signals=("Python",))
    result = evaluate_detail_locally(_detail(), config)

    assert result.decision == "PASS"
    assert result.reason != "技能、专业、学历三栏均命中"


def test_save_console_config_writes_target_filters(tmp_path, monkeypatch):
    from tests.test_web_bridge import _prepare_root

    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)

    web_bridge._save_from_console({
        "skills": ["Python", "PyTorch"],
        "majors": ["数学", "计算机"],
        "education": ["本科", "硕士"],
        "roundSize": 8,
    })

    detail = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    prefilter = json.loads((root / "config" / "prefilter.json").read_text(encoding="utf-8"))

    assert detail["target_filters"] == {
        "skills": ["Python", "PyTorch"],
        "majors": ["数学", "计算机"],
        "educations": ["本科", "硕士"],
        "extra": [],
        "skills_enabled": True,
        "majors_enabled": True,
        "educations_enabled": True,
    }
    assert detail["auto_greet"]["max_per_run"] == 8
    assert prefilter["include_keywords"] == ["Python", "PyTorch"]
    assert prefilter["major_keywords"] == ["数学", "计算机"]


def test_config_payload_exposes_filters_and_limit(tmp_path, monkeypatch):
    from tests.test_web_bridge import _prepare_root

    root = _prepare_root(tmp_path)
    detail = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    detail["target_filters"] = {
        "skills": ["Python"], "majors": ["数学"], "educations": ["本科"],
    }
    detail["auto_greet"] = {"enabled": True, "max_per_run": 7}
    (root / "config" / "detail_screening.json").write_text(
        json.dumps(detail, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(web_bridge, "ROOT", root)

    payload = web_bridge._config_payload()

    assert payload["target_filters"]["majors"] == ["数学"]
    assert payload["max_greet"] == 7


def _config_with_extra(**extra):
    return DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            majors=("数学", "计算机"),
            educations=("本科", "硕士", "博士"),
            extra=tuple(
                ExtraFilter(name=name, keywords=tuple(words))
                for name, words in extra.items()
            ),
        )
    )


def test_extra_filter_must_hit_too():
    """三栏都过了，但新增筛选项没命中，一样不发。"""
    config = _config_with_extra(城市=("北京", "上海"))

    hit = evaluate_detail_locally(_detail(summary="现居北京"), config)
    miss = evaluate_detail_locally(_detail(summary="现居广州"), config)

    assert hit.decision == "PASS"
    assert miss.decision == "REJECT"
    assert any("城市未命中" in item for item in miss.missing)


def test_all_extra_filters_are_required():
    config = _config_with_extra(城市=("北京",), 语言=("英语",))

    only_city = evaluate_detail_locally(_detail(summary="北京 普通话"), config)
    both = evaluate_detail_locally(_detail(summary="北京 英语流利"), config)

    assert only_city.decision == "REJECT"
    assert any("语言未命中" in item for item in only_city.missing)
    assert both.decision == "PASS"


def test_extra_filter_is_or_within_group():
    config = _config_with_extra(城市=("北京", "上海"))

    assert evaluate_detail_locally(_detail(summary="现居上海"), config).decision == "PASS"


def test_empty_extra_group_is_ignored():
    config = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            extra=(ExtraFilter(name="空组", keywords=()),),
        )
    )

    assert evaluate_detail_locally(_detail(), config).decision == "PASS"


def test_save_console_config_writes_extra_filters(tmp_path, monkeypatch):
    from tests.test_web_bridge import _prepare_root

    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)

    web_bridge._save_from_console({
        "skills": ["Python"],
        "majors": ["数学"],
        "education": ["本科"],
        "extraFilters": [
            {"name": "城市", "keywords": ["北京", "上海"]},
            {"name": "空的", "keywords": []},
        ],
    })

    detail = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    assert detail["target_filters"]["extra"] == [
        {"name": "城市", "keywords": ["北京", "上海"], "enabled": True}
    ]


def test_config_payload_exposes_extra_filters(tmp_path, monkeypatch):
    from tests.test_web_bridge import _prepare_root

    root = _prepare_root(tmp_path)
    detail = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    detail["target_filters"] = {
        "skills": ["Python"],
        "majors": ["数学"],
        "educations": ["本科"],
        "extra": [{"name": "城市", "keywords": ["北京"]}],
    }
    (root / "config" / "detail_screening.json").write_text(
        json.dumps(detail, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(web_bridge, "ROOT", root)

    payload = web_bridge._config_payload()

    assert payload["target_filters"]["extra"] == [{"name": "城市", "keywords": ["北京"]}]


def test_major_does_not_fall_back_to_whole_resume():
    """虚构非数学专业与含数学关键词的摘要，验证专业筛选不回退全文。"""
    detail = CandidateDetail(
        candidate_id="fictional-major-mismatch",
        school="示例工程大学",
        major="示例工程大学 2016 - 2019 机械工程 • 硕士",
        education="硕士",
        skills="Python",
        summary="虚构样例：课程涉及数学基础，使用 Python 做过简单练习。",
    )

    result = evaluate_detail_locally(
        detail, _config(majors=("数学", "统计学", "信息与计算科学"))
    )

    assert result.decision == "REJECT"
    assert "专业未命中" in result.reason


def test_major_rejects_when_education_has_no_major():
    """教育经历里只剩「硕士」= 没读到专业，按未命中处理，不再拿摘要兜底。"""
    detail = CandidateDetail(
        candidate_id="b",
        school="清华大学",
        major="硕士",
        education="硕士",
        skills="Python",
        summary="数学专业，Python 熟练",
    )

    result = evaluate_detail_locally(detail, _config(majors=("数学",)))

    assert result.decision == "REJECT"
    assert any("专业未命中" in item for item in result.missing)


def test_civil_engineering_is_not_a_math_major():
    """虚构土木工程专业与含统计关键词的摘要，验证专业筛选不回退全文。"""
    detail = CandidateDetail(
        candidate_id="fictional-civil-major",
        school="示例建设学院",
        major="示例建设学院 2014 - 2018 土木工程 • 本科",
        education="本科",
        skills="Python",
        summary="虚构样例：课程作业用到统计图表，能用 Python 整理练习数据。",
    )

    result = evaluate_detail_locally(detail, _config(majors=("数学", "统计学", "信息与计算科学")))

    assert result.decision == "REJECT"
    assert "专业未命中" in result.reason


def test_english_major_names_are_recognised():
    """海外/港校写英文专业名，只认中文关键词会全被误拒。"""
    cases = {
        "香港科技大学 2025 - 2027 operation research • 硕士": "运筹学",
        "University of Melbourne 2019 - 2021 Mathematics • 硕士": "数学",
        "NUS 2018 - 2020 Data Science • 硕士": "数据科学",
    }
    for major_text, expected in cases.items():
        detail = CandidateDetail(
            candidate_id="x", school="某大学", major=major_text,
            education="硕士", skills="Python", summary="Python 熟练",
        )
        result = evaluate_detail_locally(detail, _config(majors=("数学", "运筹学", "数据科学")))
        assert result.decision == "PASS", major_text
        assert any(expected in item for item in result.evidence), major_text


def test_disabled_skill_column_still_matches_major():
    """要看「数学专业但没写 Python」的人：关掉技能栏，专业栏照样生效。"""
    cfg = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python", "pytorch"),
            majors=("数学",),
            educations=("本科",),
            skills_enabled=False,
        )
    )
    detail = _detail(skills="Java", major="数学与应用数学")

    result = evaluate_detail_locally(detail, cfg)

    assert result.decision == "PASS"
    assert "技能未命中" not in (result.reason or "")


def test_disabled_extra_group_is_ignored():
    """停用的自定义筛选项：关键词还在，但不该再把人挡掉。"""
    cfg = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            majors=("数学",),
            educations=("本科",),
            extra=(
                ExtraFilter(name="城市", keywords=("北京",), enabled=False),
            ),
        )
    )
    detail = _detail(recent_experience="2024-2026 在上海做算法")

    result = evaluate_detail_locally(detail, cfg)

    assert result.decision == "PASS"
    assert "城市未命中" not in (result.reason or "")


def test_disabled_extra_group_keeps_keywords_in_dict():
    """停用不是删除：关键词必须原样写回配置，下次打开还能看到。"""
    group = ExtraFilter(name="城市", keywords=("北京", "上海"), enabled=False)

    payload = group.to_dict()

    assert payload["enabled"] is False
    assert payload["keywords"] == ["北京", "上海"]


def test_save_console_config_keeps_disabled_columns(tmp_path, monkeypatch):
    """停用一栏：关键词要留着，但 prefilter 和判定都不该再用它。"""
    from tests.test_web_bridge import _prepare_root

    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)

    web_bridge._save_from_console({
        "skills": ["Python"],
        "majors": ["数学"],
        "education": ["本科"],
        "skillsEnabled": False,
        "majorsEnabled": True,
        "educationsEnabled": False,
        "schoolEnabled": False,
        "schoolTiers": ["985"],
        "extraFilters": [
            {"name": "城市", "keywords": ["北京"], "enabled": False},
        ],
    })

    detail = json.loads((root / "config" / "detail_screening.json").read_text(encoding="utf-8"))
    prefilter = json.loads((root / "config" / "prefilter.json").read_text(encoding="utf-8"))

    assert detail["target_filters"]["skills"] == ["Python"]
    assert detail["target_filters"]["skills_enabled"] is False
    assert detail["target_filters"]["educations_enabled"] is False
    assert detail["target_filters"]["extra"][0]["enabled"] is False
    # 停用的栏不再拿去挡卡片
    assert prefilter["include_keywords"] == []
    # 院校档位保留，但门禁关掉
    assert detail["school_gate"]["enabled"] is False
    assert detail["school_gate"]["tiers"] == ["985"]


def test_major_only_reads_education_not_summary():
    """专业只看教育经历：自我介绍里写「数学」不算专业命中。"""
    cfg = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            majors=("数学",),
            educations=("本科",),
        )
    )
    detail = _detail(major="", summary="本人数学功底扎实，长期做数学建模")

    result = evaluate_detail_locally(detail, cfg)

    assert result.decision == "REJECT"
    assert any("专业未命中" in item for item in result.missing)
