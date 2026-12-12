(function () {
  'use strict';

  const root = document.documentElement;
  const key = 'rc.theme';
  const modes = ['system', 'light', 'dark'];
  const system = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  let preference = 'system';

  function savedMode() {
    try {
      const saved = localStorage.getItem(key);
      if (modes.includes(saved)) return saved;
      // 旧版只选择明暗底色的用户，升级后保留相应模式。
      const legacy = localStorage.getItem('rc.bg');
      const darkColors = ['ink', 'graphite', 'charcoal', 'slate', 'navy', 'cobalt', 'ocean', 'midnight',
        'teal', 'petrol', 'forest', 'moss', 'olive', 'coffee', 'bronze', 'cocoa', 'wine', 'maroon',
        'crimson', 'plum', 'indigo', 'mauve', 'rosewood', 'steel'];
      const migrated = legacy === 'porcelain' ? 'light' : darkColors.includes(legacy) ? 'dark' : 'system';
      if (legacy) localStorage.setItem(key, migrated);
      return migrated;
    } catch (error) { return preference; }
  }

  function apply() {
    const theme = preference === 'system' ? (system && system.matches ? 'dark' : 'light') : preference;
    root.setAttribute('data-theme', theme);
    root.setAttribute('data-theme-preference', preference);
    window.dispatchEvent(new CustomEvent('appearancechange', { detail: { preference, theme } }));
  }

  window.lanrenAppearance = {
    get: function () { return preference; },
    set: function (mode) {
      if (!modes.includes(mode)) return;
      preference = mode;
      try {
        localStorage.setItem(key, mode);
        localStorage.removeItem('rc.bg');
        localStorage.removeItem('rc.accent');
      } catch (error) { /* 本页仍可切换，存储可用时再保留选择。 */ }
      apply();
    }
  };

  preference = savedMode();
  apply();
  const followSystem = function () { if (preference === 'system') apply(); };
  if (system && system.addEventListener) system.addEventListener('change', followSystem);
  else if (system && system.addListener) system.addListener(followSystem);
  window.addEventListener('storage', event => {
    if (event.key === key || event.key === null) {
      preference = savedMode();
      apply();
    }
  });
})();
