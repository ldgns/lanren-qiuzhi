"""页面被外部刷新能被发现——这是「刷新就自动暂停」的地基。"""

from __future__ import annotations

from resume_assistant.live_boss import LiveBossAdapter


class _FakeCdp:
    """够用的假 CDP：只认我们打标记用的两句表达式。"""

    def __init__(self) -> None:
        self.token = ""

    def evaluate(self, expression: str):
        if expression.startswith("window.__raToken ="):
            self.token = expression.split("=", 1)[1].strip().strip("'")
            return None
        if "__raToken" in expression:
            return self.token
        raise AssertionError(f"未预期的表达式：{expression}")


def _adapter() -> LiveBossAdapter:
    adapter = LiveBossAdapter.__new__(LiveBossAdapter)
    adapter._cdp = _FakeCdp()
    adapter._session_token = ""
    adapter._reload_count = 0
    adapter._marked_reload = 0
    adapter.max_reloads = 40
    return adapter


def test_external_reload_is_detected():
    adapter = _adapter()
    adapter.mark_session()
    assert adapter.session_lost() is False

    # 页面被重载：JS 变量随之消失，等同于读回来是空串。
    adapter._cdp.token = ""
    assert adapter.session_lost() is True


def test_our_own_reload_is_not_treated_as_external():
    """程序为了换一批自己刷的页面，要重新打标记，不能误判成外部刷新。"""
    adapter = _adapter()
    adapter.mark_session()

    adapter._reload_count += 1  # load_more 里刷了一次
    adapter._cdp.token = ""      # 刷新后标记也没了

    assert adapter.session_lost() is False
    # 并且已经重新打上新标记，下一次真的外部刷新仍能识别
    adapter._cdp.token = ""
    assert adapter.session_lost() is True


def test_detail_colleague_signal_reads_progress_block():
    from resume_assistant.live_boss import _detail_colleague_signal

    html = "<div>同事沟通进度</div><div>我的沟通进度</div><div>Ta向 乔馨柠 发起沟通 [AI出题]</div>"

    assert _detail_colleague_signal(html) == "同事沟通进度"


def test_detail_colleague_signal_ignores_own_history_only():
    from resume_assistant.live_boss import _detail_colleague_signal

    html = "<div>我的沟通进度</div><div>你向Ta发起沟通 [Python 后端]</div>"

    assert _detail_colleague_signal(html) == ""


def test_detail_colleague_signal_reads_colleague_block_class():
    """BOSS 用 colleague-collaboration / mate-log-item 渲染同事沟通块。"""
    from resume_assistant.live_boss import _detail_colleague_signal

    html = '<div class="colleague-collaboration"><div class="mate-log-item">...</div></div>'

    assert _detail_colleague_signal(html) == "colleague-collaboration"
