"""按任务阶段装配求职 V3；未使用分阶段占位符的单文件提示词仍可直接使用。"""

from pathlib import Path


def read_rules(root: Path, filename: str) -> str:
    try:
        text = (root / "prompts" / filename).read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        raise ValueError(f"无法读取求职规则：prompts/{filename}") from exc
    if not text:
        raise ValueError(f"求职规则为空：prompts/{filename}")
    return text


def stage_prompt(root: Path, template: str, reference: str) -> str:
    if "{stage_reference}" not in template:
        return template
    return template.replace("{stage_reference}", read_rules(root, f"knowledge/{reference}.md"))
