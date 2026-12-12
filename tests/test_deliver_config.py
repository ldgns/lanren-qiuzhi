"""求职端投递配置的测试。

这份配置是控制台和抓取脚本之间唯一的接头：页面写、脚本读。
所以两个方向都得钉住——保存不能丢别的字段，坏数据不能让脚本跑出个错的参数。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from resume_assistant import deliver_config as dc


def test_missing_file_falls_back_to_defaults(tmp_path: Path):
    config = dc.load(tmp_path)

    # 城市不预填：新用户第一眼看到的是自己的空白，不是别人的城市。
    assert config["city"] == ""
    assert config["city_code"] == ""
    assert config["keywords"] == []
    assert config["directions"] == []


def test_broken_json_falls_back_to_defaults(tmp_path: Path):
    path = dc.config_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{ 不是合法 JSON", encoding="utf-8")

    config = dc.load(tmp_path)

    assert config["salary"] == dc.DEFAULTS["salary"]
    assert config["keywords"] == []
    assert config["directions"] == []


def test_partial_save_keeps_other_fields(tmp_path: Path):
    dc.save(tmp_path, {"city": "测试城市", "directions": ["AI 应用"], "batch_limit": 8})

    config = dc.save(tmp_path, {"keywords": ["RAG"]})

    assert config["keywords"] == ["RAG"]
    # 只传了关键词，方向和批次上限不能被重置
    assert config["directions"] == ["AI 应用"]
    assert config["batch_limit"] == 8


def test_keywords_are_deduped_and_trimmed(tmp_path: Path):
    config = dc.save(
        tmp_path,
        {"keywords": ["  RAG  ", "rag", "", "   ", "Agent", "A" * 50]},
    )

    assert config["keywords"][0] == "RAG"
    assert len([w for w in config["keywords"] if w.lower() == "rag"]) == 1
    assert all(len(word) <= dc.MAX_KEYWORD_LEN for word in config["keywords"])


def test_keyword_count_is_capped(tmp_path: Path):
    config = dc.save(tmp_path, {"keywords": [f"词{i}" for i in range(dc.MAX_KEYWORDS + 20)]})

    assert len(config["keywords"]) == dc.MAX_KEYWORDS


def test_bad_codes_fall_back(tmp_path: Path):
    config = dc.save(tmp_path, {"salary": "999", "degree": "abc", "batch_limit": 999})

    assert config["salary"] == dc.DEFAULTS["salary"]
    assert config["degree"] == dc.DEFAULTS["degree"]
    # 每次目标仍以 50 为上限，不跟随整轮有效 JD 判定上限调整。
    assert config["batch_limit"] == 50


def test_city_change_drops_stale_code(tmp_path: Path):
    config = dc.save(tmp_path, {"city": "北京"})

    # 换了城市但没给码：不能把上一座城市的码留下，否则脚本会搜错城市
    assert config["city"] == "北京"
    assert config["city_code"] == ""


def test_clearing_city_drops_code(tmp_path: Path):
    dc.save(tmp_path, {"city": "杭州", "city_code": "653"})

    config = dc.save(tmp_path, {"city": ""})

    assert config["city"] == ""
    assert config["city_code"] == ""


def test_saved_file_is_readable_json(tmp_path: Path):
    dc.save(tmp_path, {"keywords": ["大模型"]})

    raw = json.loads(dc.config_path(tmp_path).read_text(encoding="utf-8"))

    assert raw["keywords"] == ["大模型"]
    assert raw["city"] == ""


def test_salary_tolerance_is_clamped(tmp_path: Path):
    assert dc.save(tmp_path, {"salary_tolerance": -5})["salary_tolerance"] == 0
    assert dc.save(tmp_path, {"salary_tolerance": 999})["salary_tolerance"] == 50
    assert dc.save(tmp_path, {"salary_tolerance": "abc"})["salary_tolerance"] == 0


def test_salary_range_expands_both_ends():
    # 20-50K 是平台的一个可选档位；上下各浮动 3K 后得到 17-53K。
    config = dc.normalize({"salary": "406", "salary_tolerance": 3})

    assert dc.salary_range(config) == (17, 53)


def test_salary_range_never_goes_negative():
    config = dc.normalize({"salary": "403", "salary_tolerance": 50})

    assert dc.salary_range(config) == (0, 55)


def test_salary_range_for_open_ended_band():
    # 50K以上没有上限，浮动只影响下限
    config = dc.normalize({"salary": "407", "salary_tolerance": 5})

    assert dc.salary_range(config) == (45, None)


def test_salary_range_is_none_when_unlimited():
    config = dc.normalize({"salary": "401", "salary_tolerance": 10})

    assert dc.salary_range(config) is None


def test_directions_have_defaults(tmp_path: Path):
    config = dc.load(tmp_path)

    # 方向决定搜什么岗位，缺省也得有值，否则脚本没东西可搜
    assert config["directions"] == dc.DEFAULT_DIRECTIONS


def test_search_scope_is_limited_without_reducing_the_skill_capacity(tmp_path: Path):
    words = [f"方向{i}" for i in range(5)]
    config = dc.save(tmp_path, {"directions": words + ["方向1"], "search_terms": words,
                                "keywords": [f"技能{i}" for i in range(30)]})
    assert config["directions"] == words
    assert len(config["keywords"]) == 30
    before = dc.config_path(tmp_path).read_bytes()
    for key in ("directions", "search_terms"):
        with pytest.raises(ValueError, match="最多保留 5 个方向和 5 个搜索词"):
            dc.save(tmp_path, {key: words + ["额外词"]})
        assert dc.config_path(tmp_path).read_bytes() == before


def test_reading_legacy_long_search_scope_does_not_rewrite_or_trim_its_cursor_inputs(tmp_path: Path):
    path = dc.config_path(tmp_path)
    path.parent.mkdir(parents=True)
    old = {"directions": ["质量评测"], "search_terms": [f"旧搜索词{i}" for i in range(10)]}
    path.write_text(json.dumps(old), encoding="utf-8")
    before = path.read_bytes()
    assert dc.load(tmp_path)["search_terms"] == old["search_terms"]
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="最多保留 5 个方向和 5 个搜索词"):
        dc.validate_search_scope(dc.load(tmp_path))


def test_saving_keywords_keeps_directions(tmp_path: Path):
    dc.save(tmp_path, {"directions": ["AI 应用"]})

    config = dc.save(tmp_path, {"keywords": ["RAG"]})

    # 只改关键词时方向不能被清掉
    assert config["directions"] == ["AI 应用"]
    assert config["keywords"] == ["RAG"]


def test_platform_defaults_to_boss(tmp_path: Path):
    assert dc.load(tmp_path)["platform"] == "boss"


def test_unknown_platform_falls_back_to_boss(tmp_path: Path):
    # 不认识的平台不能让它生效，否则脚本会去搜一个没实现的站
    assert dc.save(tmp_path, {"platform": "58tongcheng"})["platform"] == "boss"
    assert dc.save(tmp_path, {"platform": " BOSS "})["platform"] == "boss"


def test_four_platforms_are_accepted(tmp_path: Path):
    for key in ("boss", "zhilian", "liepin", "qiancheng"):
        assert dc.save(tmp_path, {"platform": key})["platform"] == key


def test_only_implemented_platforms_can_run():
    # 页面可选的四个平台都已有对应执行链路；脚本靠这个集合决定要不要继续
    assert dc.IMPLEMENTED_PLATFORMS == {"boss", "zhilian", "liepin", "qiancheng"}


def test_combined_query_defaults_to_empty(tmp_path: Path):
    # 空表示「先用第一个方向」，不是缺数据
    assert dc.load(tmp_path)["combined_query"] == ""


def test_combined_query_is_trimmed(tmp_path: Path):
    config = dc.save(tmp_path, {"combined_query": "  AI 应用  "})

    assert config["combined_query"] == "AI 应用"


def test_long_direction_keeps_its_full_name(tmp_path: Path):
    """方向名比关键词长是正常的：括号里常带岗位细分。

    以前方向和关键词共用 20 字上限，22 字的名字会被切成
    「AI应用（AI产品运营/智能客服训练与运」，括号都没有闭合。
    """
    name = "AI应用（AI产品运营/智能客服训练与运营）"
    assert len(name) == 22

    config = dc.save(tmp_path, {"directions": [name]})

    assert config["directions"] == [name]


def test_direction_is_never_cut_inside_brackets(tmp_path: Path):
    """超过长度上限时，宁可丢掉整段括号，也不留半个。"""
    name = "人工智能应用（产品运营与智能客服训练及交付）" * 3

    config = dc.save(tmp_path, {"directions": [name]})
    kept = config["directions"][0]

    assert len(kept) <= dc.MAX_DIRECTION_LEN
    for opener, closer in (("（", "）"), ("(", ")"), ("【", "】")):
        assert kept.count(opener) == kept.count(closer)


def test_keyword_limit_stays_tight(tmp_path: Path):
    """关键词要当搜索词用，20 字上限不变。"""
    config = dc.save(tmp_path, {"keywords": ["A" * 40]})

    assert config["keywords"][0] == "A" * dc.MAX_KEYWORD_LEN


def test_manual_salary_range_overrides_the_band():
    """手填 18-45 就该是 18-45，不再受档位边界限制。"""
    config = dc.normalize({"salary_min_k": 18, "salary_max_k": 45})

    assert dc.salary_range(config) == (18, 45)
    # 达到底线的档位均纳入，包括 50K 以上。
    assert dc.salary_codes(config) == ["405", "406", "407"]


def test_salary_bands_include_jobs_ending_at_the_floor_and_higher_bands():
    """20K 正好到达底线，10–20 档以及所有更高档位都要搜。"""
    config = dc.normalize({"salary_min_k": 20, "salary_max_k": 50})

    assert dc.salary_codes(config) == ["405", "406", "407"]


def test_clearing_both_salary_inputs_means_unlimited():
    """两个框都清空 = 不限，不能退回默认的 20-50。"""
    config = dc.normalize({"salary_min_k": None, "salary_max_k": None})

    assert dc.salary_range(config) is None
    assert dc.salary_codes(config) == []


def test_salary_range_swaps_when_reversed():
    """手滑填成 50-20，按 20-50 处理，不报错也不清空。"""
    config = dc.normalize({"salary_min_k": 50, "salary_max_k": 20})

    assert dc.salary_range(config) == (20, 50)


def test_open_ended_salary_has_no_ceiling():
    """只填下限 30K 时是「30K 以上」。"""
    config = dc.normalize({"salary_min_k": 30, "salary_max_k": ""})

    assert dc.salary_range(config) == (30, None)
    assert dc.salary_codes(config) == ["406", "407"]


def test_old_config_still_translates_band_to_numbers():
    """老配置只有档位码，也要能显示成数字，页面才有的填。"""
    config = dc.normalize({"salary": "406"})

    assert (config["salary_min_k"], config["salary_max_k"]) == (20, 50)


def test_job_salary_matches_expectation():
    """岗位薪资和期望区间有交集才留。解析不了的放行给 AI 判断。"""
    band = (20, 50)

    assert dc.salary_matches("18-28K", band) is True
    assert dc.salary_matches("20-30K", band) is True
    assert dc.salary_matches("50-80K", band) is False
    assert dc.salary_matches("1-6K", band) is False
    assert dc.salary_matches("70-100K·16薪", band) is False
    assert dc.salary_matches("面议", band) is True
    assert dc.salary_matches("", band) is True
    assert dc.salary_matches("1-6K", None) is True


def test_job_seeker_config_has_no_followup_fields(tmp_path: Path):
    config = dc.load(tmp_path)
    assert "followup_enabled" not in config
    assert "followup_message" not in config


def test_legacy_followup_is_ignored_and_removed_on_next_save(tmp_path: Path):
    import json

    path = dc.config_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "directions": ["AI 应用"], "batch_limit": 7,
        "followup_enabled": True, "followup_message": "旧版话术",
    }), encoding="utf-8")

    loaded = dc.load(tmp_path)
    assert "followup_enabled" not in loaded
    assert "followup_message" not in loaded
    config = dc.save(tmp_path, {"city": "测试城市"})
    assert config["directions"] == ["AI 应用"]
    assert config["batch_limit"] == 7
    assert config["city"] == "测试城市"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "followup_enabled" not in saved
    assert "followup_message" not in saved


def test_stale_client_cannot_enable_removed_followup(tmp_path: Path):
    config = dc.save(tmp_path, {"followup_enabled": True, "followup_message": "旧页面提交"})
    assert "followup_enabled" not in config
    assert "followup_message" not in config


def test_acceptable_range_widens_both_ends():
    """浮动就是把可接受范围两头拉开，期望区间本身不变。"""
    config = dc.normalize({"salary_min_k": 10, "salary_max_k": 15, "salary_tolerance": 2})

    assert dc.salary_range(config) == (10, 15)
    assert dc.acceptable_range(config) == (8, 17)


def test_zero_tolerance_means_exact_range():
    config = dc.normalize({"salary_min_k": 10, "salary_max_k": 15, "salary_tolerance": 0})

    assert dc.acceptable_range(config) == (10, 15)


def test_acceptable_range_stays_open_ended():
    config = dc.normalize({"salary_min_k": 30, "salary_max_k": "", "salary_tolerance": 5})

    assert dc.acceptable_range(config) == (25, None)


def test_unlimited_salary_has_no_acceptable_range():
    config = dc.normalize({"salary_min_k": None, "salary_max_k": None, "salary_tolerance": 5})

    assert dc.acceptable_range(config) is None


def test_tolerance_widens_the_search_bands():
    """9K 底线覆盖 5-10K 及以上档位；浮动 5K 后，3-5K 档也会进入搜索。"""
    tight = dc.normalize({"salary_min_k": 9, "salary_max_k": 14, "salary_tolerance": 0})
    loose = dc.normalize({"salary_min_k": 9, "salary_max_k": 14, "salary_tolerance": 5})

    assert dc.salary_codes(tight) == ["404", "405", "406", "407"]
    assert dc.salary_codes(loose) == ["403", "404", "405", "406", "407"]


def test_old_band_config_does_not_apply_tolerance_twice():
    """老配置只有档位 + 浮动：浮动已经被并进区间，不能再放宽第二次。"""
    config = dc.normalize({"salary": "406", "salary_tolerance": 3})

    assert dc.salary_range(config) == (17, 53)
    assert dc.acceptable_range(config) == (17, 53)
    assert config["salary_tolerance"] == 0


def test_band_label_reads_like_a_range():
    assert dc.band_label((9, 14)) == "9-14K"
    assert dc.band_label((30, None)) == "30K 以上"
    assert dc.band_label(None) == "不限"


def test_default_salary_is_unlimited(tmp_path: Path):
    """默认不预设薪资。

    旧配置的薪资预设不应在配置缺失时重新出现，看着像「自己又变回去了」。
    """
    config = dc.load(tmp_path)

    assert config["salary"] == "401"
    assert (config["salary_min_k"], config["salary_max_k"]) == (None, None)
    assert dc.salary_range(config) is None
    assert dc.salary_codes(config) == []


def test_run_goal_has_one_default(tmp_path: Path):
    assert dc.load(tmp_path)["batch_limit"] == 5
    assert "per_run_send_limit" not in dc.load(tmp_path)


def test_legacy_zero_does_not_turn_goal_into_zero(tmp_path: Path):
    assert dc.save(tmp_path, {"batch_limit": 7, "per_run_send_limit": 0})["batch_limit"] == 7
    assert dc.save(tmp_path, {"batch_limit": ""})["batch_limit"] == 5


def test_run_goal_is_bounded_by_total_check_limit(tmp_path: Path):
    assert dc.save(tmp_path, {"batch_limit": 999})["batch_limit"] == 50
    assert dc.save(tmp_path, {"batch_limit": -5})["batch_limit"] == 1


def test_platforms_default_to_boss(tmp_path: Path):
    config = dc.load(tmp_path)

    assert config["platforms"] == ["boss"]
    assert config["platform"] == "boss"


def test_platforms_keep_order_and_drop_duplicates(tmp_path: Path):
    """顺序有意义：第一个是投递平台；重复和不认识的值都丢掉。"""
    config = dc.save(tmp_path, {"platforms": ["qiancheng", "boss", "qiancheng", "58tongcheng"]})

    assert config["platforms"] == ["qiancheng", "boss"]
    assert config["platform"] == "qiancheng"


def test_platforms_never_empty(tmp_path: Path):
    assert dc.save(tmp_path, {"platforms": []})["platforms"] == ["boss"]


def test_old_config_with_only_platform_is_migrated(tmp_path: Path):
    """老配置只有 platform，读出来要补成 [platform]，别退回 BOSS。"""
    path = dc.config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"platform": "zhilian"}', encoding="utf-8")

    config = dc.load(tmp_path)

    assert config["platforms"] == ["zhilian"]
    assert config["platform"] == "zhilian"


def test_setting_platform_keeps_working_like_before(tmp_path: Path):
    """只传 platform 的调用方（CLI、老页面）仍然能改平台。"""
    dc.save(tmp_path, {"platforms": ["boss", "zhilian"]})

    config = dc.save(tmp_path, {"platform": "liepin"})

    assert config["platforms"] == ["liepin"]
    assert config["platform"] == "liepin"


def test_run_platform_picks_the_first_implemented(tmp_path: Path):
    """四家都接了：取列表里第一个；平台码都合法，不会出现 None。"""
    config = dc.save(tmp_path, {"platforms": ["qiancheng", "zhilian", "boss"]})
    assert dc.run_platform(config) == "qiancheng"

    for key in dc.VALID_PLATFORMS:
        assert dc.run_platform(dc.save(tmp_path, {"platforms": [key]})) == key

def test_below_salary_floor_requires_a_comparable_upper_bound():
    for salary, expected in [
        ("5-7K", True), ("8K", False), ("14K", False),
        ("12-16K", False), ("25K以上", False),
        ("最高可达30K", False), ("不超过7千", True), ("至少2万/月", False),
        ("15,000-20,000元", False), ("24-36万/年", False),
        ("面议", False), ("时薪100元", False), ("日薪800元", False),
        ("底薪4K，提成最高30K", False), ("底薪3-5K+提成", False),
    ]:
        assert dc.below_salary_floor(salary, (8, 14)) is expected, salary
