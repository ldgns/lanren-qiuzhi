"""全局测试夹具。

真实运行时「下一位之前」会随机停 1~2 秒（防机器节奏），测试里没必要真的等，
统一关掉；节奏本身的取值范围另有单测覆盖。
"""

import pytest

from resume_assistant import candidate_flow


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(candidate_flow, "PACING_ENABLED", False)
