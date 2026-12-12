"""First-run settings must be usable without publishing or replacing local settings."""

import json
from pathlib import Path
import sys

import pytest

from resume_assistant import config_files


def _examples(root: Path) -> None:
    examples = root / "config" / "examples"
    examples.mkdir(parents=True)
    for name in config_files.LOCAL_CONFIG_NAMES:
        (examples / name).write_text(json.dumps({"template": name}), encoding="utf-8")


def test_first_start_copies_all_examples_and_leaves_job_seeker_unconfigured(tmp_path):
    _examples(tmp_path)

    config_files.ensure_local_configs(tmp_path)

    config = tmp_path / "config"
    for name in config_files.LOCAL_CONFIG_NAMES:
        assert json.loads((config / name).read_text(encoding="utf-8")) == {"template": name}
    assert not (config / "job_seeker.json").exists()
    assert not list(config.glob(".config-init-*"))


def test_existing_user_settings_and_newer_examples_never_replace_each_other(tmp_path):
    _examples(tmp_path)
    existing = tmp_path / "config" / "prefilter.json"
    existing.write_text('{"user_setting": true}', encoding="utf-8")

    config_files.ensure_local_configs(tmp_path)
    (tmp_path / "config" / "examples" / "prefilter.json").write_text("{}", encoding="utf-8")
    config_files.ensure_local_configs(tmp_path)

    assert json.loads(existing.read_text(encoding="utf-8")) == {"user_setting": True}


def test_concurrent_user_creation_is_not_overwritten(tmp_path, monkeypatch):
    _examples(tmp_path)
    original_link = config_files.os.link
    destination = tmp_path / "config" / "ai_worker.json"

    def link_after_user_save(source, target):
        if Path(target) == destination:
            destination.write_text('{"user_setting": true}', encoding="utf-8")
        return original_link(source, target)

    monkeypatch.setattr(config_files.os, "link", link_after_user_save)

    config_files.ensure_local_configs(tmp_path)

    assert json.loads(destination.read_text(encoding="utf-8")) == {"user_setting": True}
    assert not list((tmp_path / "config").glob(".config-init-*"))


@pytest.mark.skipif(config_files.os.name != "nt", reason="Windows rename supplies no-replace fallback")
def test_windows_without_hard_links_uses_non_replacing_rename(tmp_path, monkeypatch):
    _examples(tmp_path)

    def unsupported_link(*args):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(config_files.os, "link", unsupported_link)

    config_files.ensure_local_configs(tmp_path)

    for name in config_files.LOCAL_CONFIG_NAMES:
        assert (tmp_path / "config" / name).read_bytes() == (tmp_path / "config" / "examples" / name).read_bytes()
    assert not list((tmp_path / "config").glob(".config-init-*"))


def test_cli_initializes_before_dispatching_a_command(tmp_path, monkeypatch):
    from resume_assistant import __main__ as cli

    _examples(tmp_path)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["resume-assistant", "ai-status"])
    dispatched = []
    monkeypatch.setattr(
        cli.ai_commands, "run",
        lambda args, root: dispatched.append((root / "config" / "prefilter.json").exists()),
    )

    cli.main()

    assert dispatched == [True]


def test_direct_web_start_initializes_before_creating_server(tmp_path, monkeypatch):
    from resume_assistant import web_bridge

    _examples(tmp_path)
    monkeypatch.setattr(web_bridge, "ROOT", tmp_path)
    monkeypatch.setattr(web_bridge, "_NOTIFY_ENABLED", False)
    initialized_before_server = []

    def occupied_port(port):
        initialized_before_server.append((tmp_path / "config" / "prefilter.json").exists())
        raise OSError("test port unavailable")

    monkeypatch.setattr(web_bridge, "make_server", occupied_port)

    web_bridge.serve(8770)

    assert initialized_before_server == [True]
