"""学校门禁：985 / 211 / QS 前 100，按教育经历分段判断。"""

import json

from resume_assistant import web_bridge
from resume_assistant.detail_screening import (
    CandidateDetail,
    DetailScreeningConfig,
    EducationEntry,
    SchoolGate,
    TargetFilters,
)
from resume_assistant.live_boss import _education_entries, _highest_degree
from resume_assistant.local_evaluator import evaluate_detail_locally
from resume_assistant.school_match import match_school
from tests.test_web_bridge import _prepare_root

#: 虚构教育经历 HTML；仅用于解析与学校门禁测试，不对应真实人员。
EDU_HTML = (
    '<ul class="education">'
    '<li data-v-demo=""><h3 data-v-demo="">'
    '<span data-v-demo="" class="ellipsis-tooltip"> 墨尔本大学 <!----></span>'
    "<em data-v-demo=\"\">2017 - 2019</em></h3>"
    '<p data-v-demo=""><span data-v-demo=""> 应用数学 • 硕士 </span>'
    '<em data-v-demo="">硕士</em></p></li>'
    '<li><h3><span>示例理工学院</span><em>2013 - 2017</em></h3>'
    "<p><span>统计学 • 本科 </span><em>本科</em></p></li>"
    "</ul>"
)


def _detail(entries, **kwargs):
    fields = {
        "candidate_id": "c1",
        "education": entries[0].degree if entries else "",
        "school": " ".join(item.school for item in entries),
        "major": " ".join(f"{item.major} {item.degree}" for item in entries),
        "skills": "Python",
        "summary": "Python 数学",
        "education_entries": tuple(entries),
    }
    fields.update(kwargs)
    return CandidateDetail(**fields)


def _config(mode="any", tiers=("985", "211", "QS100"), enabled=True):
    return DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            # 使用常见数学与统计专业，此文件只关注学校门禁。
            majors=("数学", "应用数学", "统计学"),
            educations=("博士", "硕士", "本科"),
        ),
        school_gate=SchoolGate(enabled=enabled, tiers=tiers, mode=mode),
    )


# ---------- 校名匹配 ----------


def test_match_csc_985_and_211():
    assert match_school("南京大学") == "985"
    assert match_school("北京邮电大学") == "211"


def test_match_qs_top100_chinese_and_english():
    assert match_school("墨尔本大学") == "QS100"
    assert match_school("University of Melbourne") == "QS100"


def test_match_alias():
    assert match_school("浙大") == "985"
    assert match_school("中科大") == "985"


def test_independent_college_is_not_elite():
    """独立学院不能因为含母体校名就算 985。"""
    assert match_school("浙江大学城市学院") is None
    assert match_school("电子科技大学成都学院") is None


def test_faculty_of_elite_school_still_counts():
    """本校的院系仍算本校，别把「医学院」当独立学院。"""
    assert match_school("北京大学光华管理学院") == "985"
    assert match_school("上海交通大学医学院") == "985"


def test_unknown_school_returns_none():
    assert match_school("示例理工学院") is None
    assert match_school("") is None


# ---------- 教育经历拆分 ----------


def test_education_entries_are_split():
    entries = _education_entries(EDU_HTML)

    assert [item.school for item in entries] == ["墨尔本大学", "示例理工学院"]
    assert [item.degree for item in entries] == ["硕士", "本科"]
    assert entries[0].major == "应用数学"
    assert entries[0].years == "2017 - 2019"


def test_highest_degree_prefers_doctorate():
    entries = (
        EducationEntry("某大学", "数学", "本科"),
        EducationEntry("某大学", "数学", "博士"),
    )

    assert _highest_degree(entries, "") == "博士"


# ---------- 门禁判定 ----------


def test_elite_bachelor_passes():
    detail = _detail([EducationEntry("南京大学", "数学", "本科", "2007-2011")])

    result = evaluate_detail_locally(detail, _config())

    assert result.decision == "PASS"
    assert any("学校命中" in item for item in result.evidence)


def test_non_elite_bachelor_is_rejected():
    detail = _detail([EducationEntry("示例理工学院", "统计学", "本科", "2013-2017")])

    result = evaluate_detail_locally(detail, _config())

    assert result.decision == "REJECT"
    assert any("学校不符" in item for item in result.missing)


def test_qs_school_passes_as_master():
    detail = _detail([EducationEntry("墨尔本大学", "应用数学", "硕士", "2017-2019")])

    assert evaluate_detail_locally(detail, _config()).decision == "PASS"


def test_any_mode_accepts_elite_bachelor_with_plain_master():
    """本科 985 + 硕士双非：any 模式放行（和 BOSS 的「985院校」标签口径一致）。"""
    detail = _detail(
        [
            EducationEntry("上海社会科学院", "数量经济学", "硕士", "2012-2015"),
            EducationEntry("南京大学", "数学与统计", "本科", "2007-2011"),
        ]
    )

    assert evaluate_detail_locally(detail, _config(mode="any")).decision == "PASS"


def test_highest_mode_only_checks_top_degree():
    """highest 模式只看最高学历那一段：985 本科 + 双非硕士不算过。"""
    detail = _detail(
        [
            EducationEntry("上海社会科学院", "数量经济学", "硕士", "2012-2015"),
            EducationEntry("南京大学", "数学与统计", "本科", "2007-2011"),
        ]
    )

    result = evaluate_detail_locally(detail, _config(mode="highest"))

    assert result.decision == "REJECT"
    assert any("硕士" in item for item in result.missing)


def test_doctorate_is_not_gated():
    detail = _detail(
        [EducationEntry("某某大学", "数学", "博士", "2018-2022")],
        education="博士",
    )

    assert evaluate_detail_locally(detail, _config()).decision == "PASS"


def test_gate_disabled_ignores_school():
    detail = _detail([EducationEntry("示例理工学院", "统计学", "本科", "2013-2017")])

    assert evaluate_detail_locally(detail, _config(enabled=False)).decision == "PASS"


def test_gate_falls_back_to_text_when_entries_missing():
    # 专业只认教育经历，这里显式给 major；学校才走文本兜底。
    detail = _detail([], school="南京大学 数学 本科", major="数学", education="本科")

    result = evaluate_detail_locally(detail, _config())

    assert result.decision == "PASS"
    assert any("学校命中" in item for item in result.evidence)


def test_tiers_can_be_limited_to_985():
    detail = _detail([EducationEntry("北京邮电大学", "数学", "本科", "2015-2019")])

    result = evaluate_detail_locally(detail, _config(tiers=("985",)))

    assert result.decision == "REJECT"


# ---------- 配置读写 ----------


def test_school_gate_roundtrip():
    config = DetailScreeningConfig.from_dict(
        {
            "school_gate": {
                "enabled": True,
                "tiers": ["985", "qs"],
                "degrees": ["本科"],
                "mode": "highest",
            }
        }
    )

    assert config.school_gate.enabled is True
    # 只写「qs」不写名次时按 QS 前 200 算（当前 JD 的口径）；
    # 要前 100 就明确写 qs100。
    assert config.school_gate.tiers == ("985", "QS200")
    assert config.school_gate.degrees == ("本科",)
    assert config.to_dict()["school_gate"]["mode"] == "highest"


def test_saving_console_config_keeps_school_gate(tmp_path, monkeypatch):
    root = _prepare_root(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", root)
    path = root / "config" / "detail_screening.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["school_gate"] = {"enabled": True, "tiers": ["985"], "mode": "any"}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    web_bridge._save_from_console({"skills": ["Python"], "majors": ["数学"]})

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["school_gate"]["enabled"] is True
    assert saved["school_gate"]["tiers"] == ["985"]


# ---------- 档位集合（QS 前 200） ----------


def test_tiers_include_all_levels_for_elite_school():
    """清华既是 985 也在 QS 前 100，只要求「QS200」时不该被拒。"""
    from resume_assistant.school_match import match_school_tiers

    tiers = match_school_tiers("清华大学")
    assert {"985", "211", "QS100", "QS200"} <= set(tiers)

    nanjing = match_school_tiers("南京大学")
    assert {"985", "211"} <= set(nanjing)


def test_qs_200_covers_schools_outside_top_100():
    from resume_assistant.school_match import match_school_tiers

    for name in ("圣安德鲁斯大学", "卡迪夫大学", "兰卡斯特大学", "成均馆大学"):
        tiers = match_school_tiers(name)
        assert "QS200" in tiers, name


def test_school_gate_accepts_qs_200_when_asked():
    """只要求 QS200 时，QS100 的学校（名单包含关系）也要过。"""
    st_andrews = _detail(
        [EducationEntry("圣安德鲁斯大学", "数学", "硕士", "2019-2021")],
        school="圣安德鲁斯大学", major="数学 硕士", education="硕士",
    )
    config = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",), majors=("数学",), educations=("硕士",)
        ),
        school_gate=SchoolGate(enabled=True, tiers=("QS200",), mode="any"),
    )

    result = evaluate_detail_locally(st_andrews, config)

    assert result.decision == "PASS"


# ---------- 筛选项里的门槛词（打开学校开关） ----------


def test_gate_words_are_parsed_not_matched_literally():
    from resume_assistant.school_match import split_gate_words

    tiers, rest = split_gate_words(["985", "211", "qs"])
    assert tiers == {"985", "211", "QS200"}
    assert rest == []

    tiers, rest = split_gate_words(["985", "北京"])
    assert tiers == {"985"}
    assert rest == ["北京"]


def test_extra_filter_turns_on_school_gate():
    """筛选项里写「985」，相当于把学校门禁打开——哪怕配置里是关着的。"""
    detail = _detail(
        [EducationEntry("南京大学", "数学", "本科", "2018-2022")],
        school="南京大学", major="数学 本科", education="本科",
    )
    config = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            majors=("数学",),
            educations=("本科",),
            extra=(__import__(
                "resume_assistant.detail_screening", fromlist=["ExtraFilter"]
            ).ExtraFilter(name="筛选项1", keywords=("985",)),),
        ),
        school_gate=SchoolGate(enabled=False, tiers=("985", "211", "QS100")),
    )

    result = evaluate_detail_locally(detail, config)

    assert result.decision == "PASS"
    assert any("筛选项1" in item for item in result.evidence)


def test_extra_gate_word_still_rejects_non_985():
    """开关打开后还是按校名判：双非照样不过。"""
    detail = _detail(
        [EducationEntry("示例理工学院", "数学", "本科", "2018-2022")],
        school="示例理工学院", major="数学 本科", education="本科",
    )
    config = DetailScreeningConfig(
        target_filters=TargetFilters(
            skills=("Python",),
            majors=("数学",),
            educations=("本科",),
            extra=(__import__(
                "resume_assistant.detail_screening", fromlist=["ExtraFilter"]
            ).ExtraFilter(name="筛选项1", keywords=("985",)),),
        ),
        school_gate=SchoolGate(enabled=False, tiers=("985", "211", "QS100")),
    )

    result = evaluate_detail_locally(detail, config)

    assert result.decision == "REJECT"
    assert "学校不符" in result.reason
