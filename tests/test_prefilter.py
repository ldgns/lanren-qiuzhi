from resume_assistant.prefilter import CandidateCard, PrefilterConfig, evaluate_card


def test_major_required_match_opens_detail():
    config = PrefilterConfig(
        major_keywords=("数学",),
        major_policy="required",
    )
    result = evaluate_card(CandidateCard(major="数学与应用数学", other_text="Node.js"), config)
    assert result.decision == "OPEN_DETAIL"
    assert "专业:数学" in result.matched_keywords


def test_major_required_mismatch_skips():
    config = PrefilterConfig(
        major_keywords=("数学",),
        major_policy="required",
    )
    result = evaluate_card(CandidateCard(major="市场营销", other_text="Node.js"), config)
    assert result.decision == "SKIP"


def test_visual_ellipsis_does_not_imply_incomplete_major():
    config = PrefilterConfig(
        major_keywords=("数学",),
        major_policy="required",
    )
    result = evaluate_card(CandidateCard(major="数学与应用数学...", major_complete=True), config)
    assert result.decision == "OPEN_DETAIL"
    assert "专业:数学" in result.matched_keywords


def test_unrecoverable_partial_required_major_opens_detail():
    config = PrefilterConfig(
        major_keywords=("数学",),
        major_policy="required",
    )
    result = evaluate_card(CandidateCard(major="数学与应用...", major_complete=False), config)
    assert result.decision == "OPEN_DETAIL"


def test_major_ignored_does_not_filter():
    config = PrefilterConfig(
        major_keywords=("数学",),
        major_policy="ignore",
    )
    result = evaluate_card(CandidateCard(major="市场营销"), config)
    assert result.decision == "OPEN_DETAIL"


def test_school_optional_without_match_still_opens_detail():
    config = PrefilterConfig(
        school_keywords=("合肥工业大学",),
        school_policy="optional",
    )
    result = evaluate_card(CandidateCard(school="某普通大学"), config)
    assert result.decision == "OPEN_DETAIL"


def test_exclude_skips():
    config = PrefilterConfig(exclude_keywords=("销售",))
    result = evaluate_card("候选人，销售经验", config)
    assert result.decision == "SKIP"


def test_unknown_opens_detail_by_default():
    config = PrefilterConfig(include_keywords=("物理",))
    result = evaluate_card("候选人，卡片未显示专业", config)
    assert result.decision == "OPEN_DETAIL"


def test_generic_gate_checks_school_and_major_text():
    config = PrefilterConfig(
        include_keywords=("Python",),
        non_match_action="SKIP",
    )
    result = evaluate_card(CandidateCard(major="Python 应用开发"), config)
    assert result.decision == "OPEN_DETAIL"
    assert "其他:Python" in result.matched_keywords


def test_colleague_contact_marker_skips_before_other_rules():
    config = PrefilterConfig(include_keywords=("Python",), non_match_action="OPEN_DETAIL")
    result = evaluate_card(
        CandidateCard(
            candidate_id="colleague-1",
            other_text="Python 后端",
            colleague_contacted=True,
            colleague_contact_signal="data-contact",
        ),
        config,
    )
    assert result.decision == "SKIP"
    assert result.reason == "卡片标记已有同事沟通，直接跳过"
    assert result.matched_keywords == ("同事沟通:data-contact",)


def test_colleague_skip_can_be_disabled_explicitly():
    config = PrefilterConfig(
        include_keywords=("Python",),
        skip_colleague_contacted=False,
    )
    result = evaluate_card(
        CandidateCard(other_text="Python 后端", colleague_contacted=True),
        config,
    )
    assert result.decision == "OPEN_DETAIL"
