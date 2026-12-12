"""真实主题脚本在受控的系统偏好和存储事件下运行，不修改用户浏览器。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


PROJECT = Path(__file__).resolve().parents[1]
RUNTIME = r"""
const fs = require('fs'); const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const storage = new Map(Object.entries(input.saved || {}));
const listeners = {}; const attrs = {}; let mediaChange;
const media = {matches: !!input.dark};
if (input.legacyListener) media.addListener = cb => {mediaChange = cb;};
else media.addEventListener = (_, cb) => {mediaChange = cb;};
const scope = {
  document: {documentElement: {setAttribute: (name, value) => {attrs[name] = value;}}},
  localStorage: {
    getItem: key => {if (input.blocked) throw Error('storage blocked'); return storage.get(key) || null;},
    setItem: (key, value) => {if (input.blocked) throw Error('storage blocked'); storage.set(key, value);},
    removeItem: key => {if (input.blocked) throw Error('storage blocked'); storage.delete(key);}
  },
  CustomEvent: function(type, options) {this.type = type; this.detail = options.detail;},
  window: {
    addEventListener: (name, cb) => {listeners[name] = cb;},
    dispatchEvent: () => {}, matchMedia: () => media
  }
};
if (input.noMedia) delete scope.window.matchMedia;
vm.runInNewContext(code, scope);
const states = [];
function state() {states.push({theme:attrs['data-theme'], preference:scope.window.lanrenAppearance.get(), saved:Object.fromEntries(storage)});}
state();
for (const action of input.actions || []) {
  if (action.type === 'set') scope.window.lanrenAppearance.set(action.value);
  if (action.type === 'system') {media.matches = action.dark; if (mediaChange) mediaChange();}
  if (action.type === 'storage') {
    if (action.value === null) storage.clear(); else storage.set('rc.theme', action.value);
    listeners.storage({key:action.value === null ? null : 'rc.theme'});
  }
  state();
}
process.stdout.write(JSON.stringify(states));
"""


def run_theme(**options):
    node = shutil.which("node")
    if node is None:
        pytest.skip("未安装 Node.js，跳过主题脚本运行测试")
    result = subprocess.run([node, "-e", RUNTIME, str(PROJECT / "web/dist/appearance.js")],
                            input=json.dumps(options), encoding="utf-8", capture_output=True, check=True, timeout=10)
    return json.loads(result.stdout)


@pytest.mark.parametrize("legacyListener", [False, True])
def test_default_follows_system_and_explicit_mode_stops_following(legacyListener):
    states = run_theme(legacyListener=legacyListener, actions=[
        {"type": "system", "dark": True}, {"type": "set", "value": "light"},
        {"type": "system", "dark": False}, {"type": "system", "dark": True},
        {"type": "set", "value": "system"},
    ])
    assert [(state["preference"], state["theme"]) for state in states] == [
        ("system", "light"), ("system", "dark"), ("light", "light"), ("light", "light"),
        ("light", "light"), ("system", "dark"),
    ]
    assert states[-1]["saved"]["rc.theme"] == "system"


@pytest.mark.parametrize("saved,preference,theme", [
    ({"rc.bg": "porcelain", "rc.accent": "rose"}, "light", "light"),
    ({"rc.bg": "navy", "rc.accent": "cyan"}, "dark", "dark"),
    ({"rc.theme": "dark", "rc.bg": "porcelain"}, "dark", "dark"),
    ({"rc.theme": "unknown"}, "system", "light"),
    ({"rc.bg": "unknown"}, "system", "light"),
])
def test_saved_or_legacy_modes_restore_without_color_combinations(saved, preference, theme):
    [state] = run_theme(saved=saved)
    assert (state["preference"], state["theme"]) == (preference, theme)


def test_selection_persists_and_survives_a_fresh_page():
    states = run_theme(saved={"rc.bg": "navy", "rc.accent": "amber"}, actions=[{"type": "set", "value": "light"}])
    saved = states[-1]["saved"]
    assert saved == {"rc.theme": "light"}
    [reloaded] = run_theme(saved=saved, dark=True)
    assert (reloaded["preference"], reloaded["theme"]) == ("light", "light")


def test_cross_tab_theme_updates_and_storage_clear_follow_system():
    states = run_theme(dark=True, actions=[
        {"type": "storage", "value": "light"}, {"type": "storage", "value": "dark"},
        {"type": "storage", "value": None},
    ])
    assert [(state["preference"], state["theme"]) for state in states] == [
        ("system", "dark"), ("light", "light"), ("dark", "dark"), ("system", "dark"),
    ]


def test_unavailable_storage_or_media_does_not_block_manual_selection():
    states = run_theme(blocked=True, noMedia=True, actions=[
        {"type": "set", "value": "dark"}, {"type": "set", "value": "invalid"},
    ])
    assert [(state["preference"], state["theme"]) for state in states] == [
        ("system", "light"), ("dark", "dark"), ("dark", "dark"),
    ]
