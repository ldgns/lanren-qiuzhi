from resume_assistant.detail_screening import (
    CandidateDetail,
    DetailScreeningConfig,
    DetailScreeningResult,
    FollowupPlan,
    InteractionTiming,
    build_detail_prompt,
)


def test_detail_prompt_prioritizes_recent_experience_and_job_evidence():
    detail = CandidateDetail(
        major="软件工程",
        recent_experience="2024-2026 Python 后端开发",
        skills="Python, FastAPI",
    )
    config = DetailScreeningConfig(
        job_name="Python 后端实习",
        job_requirements="负责后端接口开发",
        required_signals=("Python",),
    )
    prompt = build_detail_prompt(detail, config)
    assert "近期工作" in prompt
    assert "Python 后端开发" in prompt
    assert "不要使用年龄、性别、婚育" in prompt
    assert '"decision": "PASS | REVIEW | REJECT"' in prompt


def test_detail_result_parses_fenced_json():
    result = DetailScreeningResult.from_value(
        """```json
        {"decision":"PASS","score":82,"evidence":["有 Python 后端经历"]}
        ```"""
    )
    assert result.decision == "PASS"
    assert result.score == 82
    assert result.evidence == ("有 Python 后端经历",)


def test_detail_result_rejects_unknown_decision():
    try:
        DetailScreeningResult.from_value({"decision": "MAYBE"})
    except ValueError as exc:
        assert "PASS, REVIEW, or REJECT" in str(exc)
    else:
        raise AssertionError("unknown decision should fail validation")


def test_followup_plan_is_always_manual_confirmation():
    plan = FollowupPlan.from_dict({"enabled": True, "message": "您好，补充沟通一下"})
    assert plan.enabled is True
    assert plan.requires_manual_confirmation is True
    assert plan.send_after == "MANUAL_APPROVAL"


def test_interaction_timing_is_bounded_and_round_trips():
    timing = InteractionTiming.from_dict(
        {
            "detail_review_wait_seconds": 2.5,
            "post_manual_greeting_wait_seconds": 1.5,
            "pacing_short_range": [2.0, 4.5],
            "pacing_long_range": [3.0, 6.0],
        }
    )
    assert timing.to_dict() == {
        "detail_review_wait_seconds": 2.5,
        "post_manual_greeting_wait_seconds": 1.5,
        "pacing_short_range": [2.0, 4.5],
        "pacing_long_range": [3.0, 6.0],
    }


def test_pacing_range_rejects_reversed_bounds():
    """把区间写反（[8, 3]）要当场报错，不能悄悄换成默认值继续跑。"""
    try:
        InteractionTiming.from_dict({"pacing_short_range": [8.0, 3.0]})
    except ValueError as exc:
        assert "pacing_short_range" in str(exc)
    else:
        raise AssertionError("reversed pacing range should fail validation")


def test_three_gate_wins_over_required_signals_in_prompt():
    """三栏填了就以三栏为准：提示词里不能再出现「必须 Python 证据」这种硬条件。

    换岗位时只改三栏，required_signals 是旧的 JD 残留，不该继续挡人。
    """
    from resume_assistant.detail_screening import TargetFilters

    detail = CandidateDetail(major="数学与应用数学", education="本科")
    config = DetailScreeningConfig(
        job_name="AI 训练项目",
        job_requirements="必须会 Python，数学背景优先",
        required_signals=("明确的 Python 证据",),
        target_filters=TargetFilters(
            skills=("Python", "R语言"),
            majors=("数学", "统计"),
            educations=("本科", "硕士"),
        ),
    )
    prompt = build_detail_prompt(detail, config)

    assert "明确的 Python 证据" not in prompt
    assert "系统已按这三栏校验通过" in prompt
    assert "技能：Python、R语言" in prompt
    assert "专业：数学、统计" in prompt


def test_prompt_falls_back_to_required_signals_without_three_gate():
    detail = CandidateDetail(major="软件工程")
    config = DetailScreeningConfig(
        job_name="Python 后端",
        job_requirements="负责后端接口开发",
        required_signals=("Python",),
    )
    prompt = build_detail_prompt(detail, config)

    assert "岗位必需信号：Python" in prompt
