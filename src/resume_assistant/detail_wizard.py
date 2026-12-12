from __future__ import annotations

from pathlib import Path

from .detail_screening import (
    DetailScreeningConfig,
    FitChecks,
    FollowupPlan,
    InteractionTiming,
    save_detail_config,
)


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "detail_screening.json"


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


def run_detail_wizard() -> DetailScreeningConfig:
    print("懒人求职：详情初筛配置向导")
    print("这些内容会交给详情判断 Agent，先确认岗位要求再使用。\n")
    job_name = _ask("岗位或合作方向名称")
    requirements = _ask("岗位要求或 JD（可直接粘贴一行或摘要）")
    required = _split(_ask("必须满足的岗位信号（可留空）"))
    preferred = _split(_ask("优先考虑的岗位信号（可留空）"))
    position_keywords = _split(
        _ask("期望岗位关键词，如算法工程师、AI训练、数学（可留空）")
    )
    engagement_keywords = _split(
        _ask("合作方式关键词，如兼职、项目合作、远程、灵活（可留空）")
    )
    availability_keywords = _split(
        _ask("到岗或时间关键词，如在校、月内到岗、可兼职（可留空）")
    )
    location_keywords = _split(_ask("地点关键词，如合肥、远程（可留空）"))
    salary_max_text = _ask("可接受的月薪上限（K，可留空；无法比较时留空）")
    salary_max = None
    if salary_max_text:
        try:
            salary_max = max(0.0, float(salary_max_text))
        except ValueError:
            print("月薪上限格式无法识别，已按未设置处理。")
    recent_text = _ask("重点关注最近多少个月的经历", "24")
    try:
        recent_months = max(0, int(recent_text))
    except ValueError:
        recent_months = 24

    followup_enabled = _ask("通过初筛后是否准备跟随话术？yes / no", "no").lower() in {
        "yes", "y", "是"
    }
    followup_message = ""
    if followup_enabled:
        followup_message = _ask("跟随话术内容（可粘贴一整段，暂不自动发送）")

    detail_wait_text = _ask("打开详情后等待几秒再进行判断（0-10，默认 2.5）", "2.5")
    post_greeting_wait_text = _ask(
        "人工确认打招呼成功后，等待几秒再准备跟随草稿（0-10，默认 1.5）",
        "1.5",
    )
    try:
        detail_wait = min(10.0, max(0.0, float(detail_wait_text)))
    except ValueError:
        detail_wait = 2.5
    try:
        post_greeting_wait = min(10.0, max(0.0, float(post_greeting_wait_text)))
    except ValueError:
        post_greeting_wait = 1.5

    config = DetailScreeningConfig(
        job_name=job_name,
        job_requirements=requirements,
        required_signals=tuple(required),
        preferred_signals=tuple(preferred),
        recent_months=recent_months,
        fit_checks=FitChecks(
            position_keywords=tuple(position_keywords),
            engagement_keywords=tuple(engagement_keywords),
            availability_keywords=tuple(availability_keywords),
            location_keywords=tuple(location_keywords),
            salary_max_k=salary_max,
        ),
        followup=FollowupPlan(
            enabled=bool(followup_message),
            message=followup_message,
            send_after="MANUAL_APPROVAL",
            requires_manual_confirmation=True,
        ),
        timing=InteractionTiming(
            detail_review_wait_seconds=detail_wait,
            post_manual_greeting_wait_seconds=post_greeting_wait,
        ),
    )
    save_detail_config(CONFIG_PATH, config)
    print(f"\n已写入：{CONFIG_PATH}")
    print(config.to_dict())
    return config
