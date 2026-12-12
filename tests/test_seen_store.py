"""断点续跑：记住看过谁，重新开跑时从没看过的人开始。"""
import time

from resume_assistant.seen_store import SeenStore


def test_mark_then_load(tmp_path):
    store = SeenStore(tmp_path / "seen.sqlite3")
    store.mark("c1", "张三", "PASS")

    assert store.load(14) == {"c1"}
    assert store.count() == 1


def test_second_run_skips_seen_people(tmp_path):
    store = SeenStore(tmp_path / "seen.sqlite3")
    store.mark("c1", "张三", "PASS")
    store.mark("c2", "李四", "REVIEW")

    assert store.load(14) == {"c1", "c2"}


def test_prune_drops_expired(tmp_path):
    store = SeenStore(tmp_path / "seen.sqlite3")
    store.mark("old", "旧记录", "PASS")
    with store._connect() as db:
        db.execute(
            "UPDATE seen_candidates SET seen_at=? WHERE candidate_id='old'",
            (time.time() - 30 * 86400,),
        )

    removed = store.prune(14)

    assert removed == 1
    assert store.load(14) == set()


def test_load_respects_window(tmp_path):
    store = SeenStore(tmp_path / "seen.sqlite3")
    store.mark("recent", "近的", "PASS")
    store.mark("stale", "远的", "PASS")
    with store._connect() as db:
        db.execute(
            "UPDATE seen_candidates SET seen_at=? WHERE candidate_id='stale'",
            (time.time() - 20 * 86400,),
        )

    assert store.load(14) == {"recent"}
