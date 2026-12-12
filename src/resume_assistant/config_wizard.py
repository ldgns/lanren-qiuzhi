from __future__ import annotations

from pathlib import Path

from .prefilter import PrefilterConfig, save_config


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "prefilter.json"


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or default


def _split(value: str) -> list[str]:
    return [
        item.strip()
        for item in value.replace("，", ",").replace("、", ",").split(",")
        if item.strip()
    ]


def _policy(label: str) -> str:
    value = _ask(f"{label}参与筛选吗？required / optional / ignore", "optional").lower()
    return value if value in {"required", "optional", "ignore"} else "optional"


def _yes(value: str) -> bool:
    return value.strip().lower() in {"y", "yes", "是", "是的", "true", "1"}


def run_wizard() -> PrefilterConfig:
    print("懒人求职：预筛规则配置向导")
    print("先决定学校和专业是否参与筛选，再填写关键词。\n")
    job_name = _ask("岗位或合作方向名称")

    major_policy = _policy("专业")
    major_keywords = _split(_ask("专业关键词（可留空）")) if major_policy != "ignore" else []
    school_policy = _policy("学校")
    school_keywords = _split(_ask("学校关键词（可留空）")) if school_policy != "ignore" else []
    include = _split(_ask("其他卡片关键词，如技能、方向、职位（可留空）"))
    exclude = _split(_ask("明确排除的关键词（可留空）"))
    action = _ask("没有命中时，SKIP 还是 OPEN_DETAIL", "OPEN_DETAIL").upper()
    if action not in {"SKIP", "OPEN_DETAIL"}:
        action = "OPEN_DETAIL"
    min_hits_text = _ask("至少命中几个其他卡片关键词", "1")
    try:
        min_hits = max(1, int(min_hits_text))
    except ValueError:
        min_hits = 1
    skip_colleague = _yes(
        _ask("卡片标记已有同事沟通时直接跳过吗？yes / no", "yes")
    )

    if major_policy == "required" and not major_keywords:
        print("专业设为 required 但没有关键词，已改为 optional，避免误跳过候选人。")
        major_policy = "optional"
    if school_policy == "required" and not school_keywords:
        print("学校设为 required 但没有关键词，已改为 optional，避免误跳过候选人。")
        school_policy = "optional"
    if action == "SKIP" and not (
        include
        or (major_policy == "required" and major_keywords)
        or (school_policy == "required" and school_keywords)
    ):
        print("当前没有可执行的硬筛条件，已改为 OPEN_DETAIL，避免把所有候选人直接跳过。")
        action = "OPEN_DETAIL"

    config = PrefilterConfig(
        job_name=job_name,
        include_keywords=tuple(include),
        exclude_keywords=tuple(exclude),
        major_keywords=tuple(major_keywords),
        school_keywords=tuple(school_keywords),
        major_policy=major_policy,
        school_policy=school_policy,
        non_match_action=action,
        min_include_hits=min_hits,
        skip_colleague_contacted=skip_colleague,
    )
    save_config(CONFIG_PATH, config)
    print(f"\n已写入：{CONFIG_PATH}")
    print("配置内容：")
    print(config.to_dict())
    return config
