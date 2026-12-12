/* 控制台接线：把 window.ResumeConsole 接到本地桥接服务上。
 *
 * 页面本身（console.html）是纯静态壳，所有数据都从这里灌进去：
 * 启动/暂停/退出 → /api/run/*，数据轮询 /api/run，日志轮询 /api/logs。
 *
 * 只跑真实链路：点了开始就去连 BOSS 专用浏览器。模拟数据保留在后端
 * （POST /api/run 传 demo=true），仅供自动化测试，界面上不再暴露。
 */
(function () {
  'use strict';

  var RC = window.ResumeConsole;
  if (!RC) return;

  function deliverTargetCount(value) {
    var count = Math.trunc(Number(value));
    return String(value == null ? '' : value).trim() && Number.isFinite(count)
      ? Math.min(50, Math.max(1, count)) : 5;
  }

  (function wireSidebarResize() {
    var divider = document.getElementById('consoleSidebarResizer');
    if (!divider) return;
    var app = divider.closest('.app');
    var minWidth = Number(divider.getAttribute('aria-valuemin'));
    var maxWidth = Number(divider.getAttribute('aria-valuemax'));
    var width = Number(divider.getAttribute('aria-valuenow'));
    var drag = null;
    var storageKey = 'rc.console.sidebarWidth';

    function setWidth(value) {
      width = Math.min(maxWidth, Math.max(minWidth, Math.round(value)));
      app.style.setProperty('--sidebar-width', width + 'px');
      divider.setAttribute('aria-valuenow', String(width));
    }

    function saveWidth() {
      try { window.localStorage.setItem(storageKey, String(width)); } catch (error) { /* 当页仍可调整 */ }
    }

    try {
      var saved = Number(window.localStorage.getItem(storageKey));
      if (Number.isFinite(saved) && saved > 0) setWidth(saved);
    } catch (error) { /* 使用默认宽度 */ }

    divider.addEventListener('pointerdown', function (event) {
      if (event.button !== 0 || drag) return;
      drag = { id: event.pointerId, x: event.clientX, width: width };
      divider.setPointerCapture(event.pointerId);
      divider.focus({ preventScroll: true });
      app.classList.add('sidebar-resizing');
      event.preventDefault();
    });
    divider.addEventListener('pointermove', function (event) {
      if (drag && drag.id === event.pointerId) setWidth(drag.width + event.clientX - drag.x);
    });
    ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(function (type) {
      divider.addEventListener(type, function (event) {
        if (!drag || drag.id !== event.pointerId) return;
        drag = null;
        app.classList.remove('sidebar-resizing');
        saveWidth();
      });
    });
    divider.addEventListener('keydown', function (event) {
      var values = { ArrowLeft: width - 8, ArrowRight: width + 8, Home: minWidth, End: maxWidth };
      if (!Object.prototype.hasOwnProperty.call(values, event.key)) return;
      event.preventDefault();
      setWidth(values[event.key]);
      saveWidth();
    });
  })();

  var running = false;
  var lastRunState = 'idle';
  // 已经点了「退出」，但这一位还在收尾：按钮显示退出中，别再让人重复点。
  var stopping = false;
  var timer = null;
  var seenLogs = 0;

  // 直达链接：和脚本读取的是同一个页面（牛人推荐页），点开直接去登录/核对。
  var BOSS_URL = 'https://www.zhipin.com/web/chat/recommend';

  function toast(message) {
    var box = document.getElementById('bridge-toast');
    if (!box) {
      box = document.createElement('div');
      box.id = 'bridge-toast';
      box.style.cssText = [
        'position:fixed', 'left:50%', 'top:28px', 'transform:translateX(-50%)',
        'z-index:10000', 'padding:10px 18px', 'border-radius:10px',
        'background:var(--panel-strong)', 'color:var(--text)', 'border:1px solid var(--line-strong)',
        'font-size:13px', 'line-height:1.5', 'box-shadow:var(--shadow)',
        'opacity:0', 'transition:opacity .18s', 'pointer-events:none'
      ].join(';');
      document.body.appendChild(box);
    }
    box.textContent = message;
    box.style.opacity = '1';
    clearTimeout(box._timer);
    box._timer = setTimeout(function () { box.style.opacity = '0'; }, 2600);
  }

  /* ---------- 请求封装 ----------
   * 页面本身只提供 UI，没有 fetch；早前版本这三个函数被误删，
   * 结果脚本执行到第一行请求就抛 ReferenceError，状态灯永远停在「连接中」。 */
  function request(path, options, explainError) {
    var controller = new AbortController();
    var timerId = setTimeout(function () { controller.abort(); }, 15000);
    var settings = options || {};
    settings.cache = 'no-store';
    settings.signal = controller.signal;
    return fetch(path, settings).then(function (response) {
      clearTimeout(timerId);
      if (!response.ok) {
        var status = 'HTTP ' + response.status;
        if (!explainError) throw new Error(status);
        return response.json().catch(function () { return {}; }).then(function (data) {
          var error = new Error((data && data.error) || status);
          error.status = response.status;
          throw error;
        });
      }
      return response.json();
    }, function (error) {
      clearTimeout(timerId);
      throw error;
    });
  }

  function api(path) {
    return request(path);
  }

  function post(path, body, explainError) {
    return request(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    }, explainError);
  }

  function log(level, message) {
    if (typeof window.addLog === 'function') {
      window.addLog(level, message);
      return;
    }
    var box = document.getElementById('logBox');
    if (!box) return;
    // 和 console.html 里的 addLog 一样：用户在往回翻时别抢滚动条。
    var stick = box.scrollHeight - box.scrollTop - box.clientHeight <= 24;
    var line = document.createElement('div');
    line.className = 'log-line ' + (level || 'info');
    line.textContent = '[' + (level || 'info') + '] ' + message;
    box.appendChild(line);
    if (stick) box.scrollTop = box.scrollHeight;
  }

  function addSkillTags(list) {
    if (!list || !list.length) return;
    if (typeof window.addSkills === 'function') {
      window.addSkills(list.join('，'));
      return;
    }
    var host = document.getElementById('skillTags');
    if (!host) return;
    list.forEach(function (word) {
      var text = String(word || '').trim();
      if (!text) return;
      var exists = false;
      host.querySelectorAll('.tag').forEach(function (tag) {
        if (tag.dataset.skill === text) exists = true;
      });
      if (exists) return;
      var tag = document.createElement('span');
      tag.className = 'tag';
      tag.dataset.skill = text;
      tag.textContent = text;
      host.appendChild(tag);
    });
  }

  function verdictClass(value) {
    return { PASS: 'pass', REVIEW: 'review', REJECT: 'skip' }[value] || 'skip';
  }

  function toRow(record) {
    var info = [record.education, record.major, record.school]
      .filter(Boolean)
      .join(' · ');
    return {
      name: record.name || record.id || '—',
      info: info || '未读到学校专业',
      verdict: verdictClass(record.detail),
      label: record.detail || '—',
      // 契合度接口还没产出，不填假数字。
      fit: '—',
      fitClass: 'mid',
      note: record.reason || '',
      status: record.greet_status || '—'
    };
  }

  /** 把 /api/run 的快照灌进页面。 */
  function paint(run) {
    var records = run.records || [];
    RC.setRecords(records.map(toRow));
    RC.setStats(run.stats || {
      scanned: records.length,
      contacted: records.filter(function (r) { return r.greeted; }).length,
      followed: 0,
      pending: records.filter(function (r) { return r.detail === 'REVIEW'; }).length
    });

    var runState = run.running
      ? (run.run_state === 'paused' ? 'paused' : 'running')
      : 'idle';
    running = runState !== 'idle';
    lastRunState = runState;
    RC.setRunState(runState);
    if (runState === 'idle') {
      stopping = false;
      // 之前点了「退出中…」，这一轮结束后要把文字和可点状态还回去，
      // 否则按钮会一直停在「退出中…」，下次想退出还以为没反应。
      var idleStop = document.getElementById('stopBtn');
      if (idleStop) {
        idleStop.disabled = true;
        idleStop.textContent = '退出';
      }
    } else if (stopping) {
      var stopBtn = document.getElementById('stopBtn');
      if (stopBtn) {
        stopBtn.disabled = true;
        stopBtn.textContent = '退出中…';
      }
    }
    if (!running) {
      // 页面会把按钮留成 disabled，不恢复下次就点不动。
      var button = document.getElementById('startBtn');
      if (button && button.disabled) button.disabled = false;
    }

    if (run.error) {
      if (lastRunError !== run.error) {
        lastRunError = run.error;
        log('error', run.error);
      }
    } else {
      lastRunError = '';
    }

    // 人工审核：后端在等人时会阻塞，这里把等待状态显示出来。
    renderReview(run.review);
  }

  /* ---------- 人工审核 ----------
   * 后端遇到「不确定」的人会阻塞，把状态放进 /api/run 的 review 字段：
   * {active, remaining, name, reason, evidence, missing}。
   *
   * 这里只做两件事：显示它、把人做的选择送回去。两种选择都不会打招呼
   * ——点「跳过此人」不发；倒计时到 0 也是不发，只让本轮继续下一位。
   * 所以文案不能说「继续」，那会让人以为点了就发。
   */

  var reviewEls = null;
  var reviewOpen = false;
  var reviewBusy = false;
  var reviewTitle = document.title;
  var reviewCfg = { recruit: true };

  function ensureReviewBox() {
    if (reviewEls) return reviewEls;

    var style = document.createElement('style');
    style.textContent = [
      '.review-mask{position:fixed;inset:0;z-index:10005;display:none;align-items:center;justify-content:center;padding:24px;background:var(--overlay)}',
      '.review-mask.open{display:flex}',
      '.review-card{width:520px;max-width:100%;background:var(--panel-strong);border:1px solid var(--line-strong);',
      'border-radius:16px;box-shadow:var(--shadow);padding:22px 24px 18px;color:var(--text);',
      'font-family:var(--sans);animation:reviewIn .16s ease-out}',
      '@keyframes reviewIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}',
      '.review-head{display:flex;align-items:center;gap:9px;margin-bottom:7px}',
      '.review-mark{width:7px;height:7px;border-radius:2px;background:var(--amber);flex:none}',
      '.review-title{font-size:12px;font-weight:600;color:var(--amber);letter-spacing:.02em}',
      '.review-count{margin-left:auto;font-family:var(--mono);font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}',
      '.review-name{font-size:19px;font-weight:600;line-height:1.35;margin-bottom:8px;word-break:break-all}',
      '.review-reason{font-size:13px;line-height:1.7;color:var(--muted);white-space:pre-wrap;margin-bottom:10px}',
      '.review-evidence{margin:0 0 14px;padding-left:18px;font-size:12.5px;line-height:1.7;color:var(--faint)}',
      '.review-evidence li{margin:2px 0}',
      '.review-actions{display:flex;gap:10px;align-items:center;margin-top:4px}',
      '.review-actions .run-btn{flex:1 1 auto}',
      '.review-foot{margin-top:12px;font-size:11.5px;line-height:1.6;color:var(--faint)}'
    ].join('');
    document.head.appendChild(style);

    var mask = document.createElement('div');
    mask.className = 'review-mask';
    mask.id = 'reviewMask';
    mask.innerHTML =
      '<div class="review-card" role="dialog" aria-modal="true" aria-labelledby="reviewTitleText" aria-describedby="reviewReasonText">' +
        '<div class="review-head"><span class="review-mark"></span>' +
          '<span class="review-title" id="reviewTitleText">等你确认</span>' +
          '<span class="review-count" id="reviewCount"></span></div>' +
        '<div class="review-name" id="reviewName"></div>' +
        '<div class="review-reason" id="reviewReasonText"></div>' +
        '<ul class="review-evidence" id="reviewEvidence"></ul>' +
        '<div class="review-actions">' +
          '<button class="run-btn" id="reviewSkip" type="button">跳过此人，继续</button>' +
          '<button class="ghost-btn stop" id="reviewStop" type="button">停止本轮</button>' +
        '</div>' +
        '<div class="review-foot">不点的话，倒计时结束就跳过这个人（不打招呼），本轮继续下一位。</div>' +
      '</div>';
    document.body.appendChild(mask);

    reviewEls = {
      mask: mask,
      count: mask.querySelector('#reviewCount'),
      name: mask.querySelector('#reviewName'),
      reason: mask.querySelector('#reviewReasonText'),
      evidence: mask.querySelector('#reviewEvidence'),
      skip: mask.querySelector('#reviewSkip'),
      stop: mask.querySelector('#reviewStop')
    };
    reviewEls.skip.addEventListener('click', function () { resolveReview('continue'); });
    reviewEls.stop.addEventListener('click', function () { resolveReview('stop'); });
    return reviewEls;
  }

  function resolveReview(decision) {
    if (reviewBusy) return;
    reviewBusy = true;
    var els = ensureReviewBox();
    els.skip.disabled = true;
    els.stop.disabled = true;
    post('/api/review', { decision: decision }).then(function (data) {
      if (!data || !data.ok) throw new Error((data && data.error) || '这次确认已经过期了');
      // 主动收起：等下一次轮询会把弹窗多留一秒，看着像没点上。
      hideReview();
      log(decision === 'stop' ? 'warn' : 'info',
        decision === 'stop' ? '人工审核：你选择了停止本轮' : '人工审核：跳过这个人，本轮继续');
    }).catch(function (error) {
      toast('确认没送达：' + error.message);
    }).then(function () {
      reviewBusy = false;
      els.skip.disabled = false;
      els.stop.disabled = false;
    });
  }

  function hideReview() {
    if (reviewEls) reviewEls.mask.classList.remove('open');
    if (reviewOpen) {
      reviewOpen = false;
      document.title = reviewTitle;
    }
  }

  function renderReview(rev) {
    if (!rev || !rev.active) {
      hideReview();
      return;
    }
    var els = ensureReviewBox();
    if (!reviewOpen) {
      reviewOpen = true;
      reviewTitle = document.title.replace(/^\(\d+\)\s*/, '');
      // 切到别的工作窗口时任务栏也能看见；这里不发音，开会时不会突然响。
      document.title = '(1) 等你确认 · ' + reviewTitle;
    }
    els.mask.classList.add('open');

    els.name.textContent = rev.name || '这位候选人';
    els.reason.textContent = rev.reason || 'AI 判断拿不准，需要你看一眼。';
    var evidence = (rev.evidence || []).slice(0, 4);
    els.evidence.innerHTML = '';
    evidence.forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = String(item);
      els.evidence.appendChild(li);
    });
    els.evidence.style.display = evidence.length ? '' : 'none';

    var left = Number(rev.remaining);
    els.count.textContent = isFinite(left) ? Math.max(0, left) + ' 秒后自动跳过' : '';
  }

  /* 招聘端人工审核开关。
   * 简易模式不产出「需要你判断」的结论，所以那个开关置灰——不是这一轮的值失效，
   * 是这种模式下它没有作用对象。 */
  function syncReviewToggles() {
    var simple = currentMode() === 'simple';
    var box = document.getElementById('reviewRecruit');
    var hint = document.getElementById('reviewRecruitHint');
    if (box) box.disabled = simple;
    if (hint) hint.textContent = simple ? '简易模式不询问' : '';
  }

  function loadReviewSettings() {
    return api('/api/review/settings').then(function (data) {
      var saved = (data && data.settings) || {};
      reviewCfg.recruit = saved.recruit !== false;
      var recruit = document.getElementById('reviewRecruit');
      if (recruit) recruit.checked = reviewCfg.recruit;
      syncReviewToggles();
    }).catch(function () {
      // 读不到就保持默认（开）：默认不打扰用户，也不误报。
    });
  }

  function saveReviewSetting(board, value) {
    var body = {};
    body[board] = value;
    post('/api/review/settings', body).then(function (data) {
      if (!data || !data.ok) throw new Error((data && data.error) || '保存失败');
      reviewCfg[board] = !!data.settings[board];
      log('info', '人工审核（收简历）：'
        + (reviewCfg[board] ? '开' : '关'));
    }).catch(function (error) {
      var el = document.getElementById('reviewRecruit');
      if (el) el.checked = !value;
      toast('人工审核开关没保存上：' + error.message);
    });
  }

  function wireReviewSettings() {
    [['reviewRecruit', 'recruit']].forEach(function (pair) {
      var el = document.getElementById(pair[0]);
      if (!el) return;
      el.addEventListener('change', function () { saveReviewSetting(pair[1], el.checked); });
    });
    // 模式切换由页面自己的监听器更新，等一拍再读。
    document.querySelectorAll('#modeChoices .choice').forEach(function (button) {
      button.addEventListener('click', function () { setTimeout(syncReviewToggles, 0); });
    });
    loadReviewSettings();
  }

  var riskTick = 0;

  function poll() {
    return api('/api/run').then(function (run) {
      paint(run);
      if (run.running && (++riskTick % 4 === 0)) watchRisk();
      if (!run.running && timer) {
        clearInterval(timer);
        timer = null;
      }
    }).catch(function (error) {
      log('error', '读取运行状态失败：' + error.message);
    });
  }

  function startPolling() {
    running = true;
    if (timer) return;
    timer = setInterval(poll, 1000);
    poll();
  }

  /** 增量拉取后端日志：只追加没见过的行。 */
  function pullLogs() {
    api('/api/logs?limit=200').then(function (data) {
      var lines = data.lines || [];
      if (lines.length < seenLogs) seenLogs = 0;   // 日志被清空或轮转
      lines.slice(seenLogs).forEach(function (line) {
        log(line.level || 'info', line.message || '');
      });
      seenLogs = lines.length;
    }).catch(function () { /* 日志读不到不打扰用户 */ });
  }

  function currentMode() {
    var active = document.querySelector('#modeChoices .choice.active');
    return active ? active.dataset.mode : 'simple';
  }

  /** 简易模式只看关键词，岗位要求（JD）对它没有意义，整块收起。 */
  function applyModeVisibility() {
    var field = document.getElementById('requirementField');
    if (!field) return;
    var simple = currentMode() === 'simple';
    field.style.display = simple ? 'none' : '';
    if (simple) field.classList.remove('invalid');
  }

  function watchModeSwitch() {
    document.querySelectorAll('#modeChoices .choice').forEach(function (button) {
      button.addEventListener('click', function () {
        // 页面自己的监听器先改 active，这里等一拍再读最新状态。
        setTimeout(applyModeVisibility, 0);
      });
    });
  }

  /** 三栏缺哪一栏就列出来；AI 模式还要岗位要求。 */
  function missingFilters() {
    var missing = [];
    if (!document.querySelectorAll('#skillTags .tag').length) missing.push('技能');
    if (!document.querySelectorAll('#majorTags .tag').length) missing.push('专业');
    if (!document.querySelectorAll('#eduMenu input:checked').length) missing.push('学历');
    if (currentMode() === 'ai') {
      var requirements = document.getElementById('requirements');
      if (!requirements || !requirements.value.trim()) missing.push('岗位要求');
    }
    return missing;
  }

  function hasScreeningConfig() {
    return missingFilters().length === 0;
  }

  function missingConfigHint() {
    var missing = missingFilters();
    return '还没有配置筛选：请先在「' + missing.join('」「') + '」里填写';
  }

  /** 页面自己会在配置为空时把按钮置灰，置灰后点击连事件都不触发。
      这里让它保持可点，点击时由下面那个捕获阶段监听器判断并给出提示。 */
  function keepStartClickable() {
    var button = document.getElementById('startBtn');
    if (!button) return;
    button.disabled = false;
    new MutationObserver(function () {
      if (!running && button.disabled) button.disabled = false;
    }).observe(button, { attributes: true, attributeFilter: ['disabled'] });
  }

  function guardStartClick() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      var button = target && target.closest ? target.closest('#startBtn') : null;
      if (!button) return;
      // 暂停中按钮显示的是「继续运行」，这时候必须放行；
      // 以前只判断 running，暂停（running 仍为 true）会把点击吞掉，
      // 表现就是「点继续运行没反应」。
      if (lastRunState === 'paused') return;
      if (running) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      if (!hasScreeningConfig()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        toast(missingConfigHint());
      }
    }, true);
  }

  var riskShownType = '';
  var riskMisses = 0;
  var lastRunError = '';

  /** 页面只记风险日志；后台会把全局提醒送到 Windows 通知中心。 */
  function reportRiskOnce(key, risk) {
    if (riskShownType === key) return false;
    riskShownType = key;
    log('warn', (risk.title || '需要你处理一下') + '：' + (risk.detail || ''));
    return true;
  }

  function watchRisk() {
    api('/api/risk').then(function (risk) {
      if (risk && risk.active) {
        reportRiskOnce(risk.type, risk);
        return;
      }
      // 浏览器没开这件事不该一直弹：侧栏状态已经写着「未连接」，
      // 真要点开始运行 / 开始跟进时，按钮那边会当场告诉他。
      // 只有「跑到一半掉线」才值得打断——那才是真的会卡住。
      if (risk && risk.reason === 'no_browser') {
        riskMisses += 1;
        if (!running && !wechatRunRunning) {
          // 空闲时不记录浏览器未打开状态。
          if (riskShownType) {
            riskShownType = '';
          }
          return;
        }
        if (riskMisses < 2) return;
        reportRiskOnce('no_browser', {
          title: '浏览器掉线了',
          detail: '这一轮已经停住：重新打开专用浏览器并登录 BOSS，再点开始运行'
        });
        return;
      }
      riskMisses = 0;
      if (riskShownType) {
        riskShownType = '';
        log('info', '浏览器已就绪');
      }
    }).catch(function () { /* 探测失败不打扰用户 */ });
  }

  function currentPage() {
    var active = document.querySelector('#nav .nav-item.active');
    return active ? active.dataset.page : 'overview';
  }

  function syncBossLink() {
    var button = document.getElementById('bossLink');
    if (!button) return;
    // 只在第一页（运行总览）显示：其它页标题右边已经有「保存设置」之类的按钮，
    // 固定定位的胶囊会叠上去。
    button.style.display = currentPage() === 'overview' ? '' : 'none';
  }

  function showShutdownMask() {
    if (document.getElementById('shutdownMask')) return;
    var mask = document.createElement('div');
    mask.id = 'shutdownMask';
    mask.className = 'shutdown-mask';
    mask.innerHTML =
      '<div class="shutdown-card">' +
      '<div style="font-size:16px;margin-bottom:8px">服务已停止</div>' +
      '<div style="color:var(--muted);font-size:12.5px">可以直接关闭这个页面；下次使用请打开「懒人求职」启动器</div>' +
      '</div>';
    document.body.appendChild(mask);
  }

  function wireShutdown() {
    var button = document.getElementById('shutdownBtn');
    if (!button) return;
    button.addEventListener('click', function () {
      if (!window.confirm('停止服务后需要重新双击桌面图标才能启动。\n确定停止？')) return;
      button.disabled = true;
      var label = button.textContent;
      button.textContent = '正在停止…';
      post('/api/shutdown', {}).then(showShutdownMask).catch(function () {
        // 服务已经断开了，请求失败也是停成功。
        showShutdownMask();
      }).then(function () {
        button.disabled = false;
        button.textContent = label;
      });
    });
  }

  function injectBossLink() {
    if (document.getElementById('bossLink')) return;
    // 用按钮而不是 <a href>：默认浏览器打开没有意义，必须落到脚本操作的那个 Edge。
    var button = document.createElement('button');
    button.id = 'bossLink';
    button.type = 'button';
    button.textContent = '在专用浏览器打开 BOSS ↗';
    button.title = '由本地脚本把专用 Edge 切到牛人推荐页并置前';
    // 放进「收取简历」的页头右侧，不再固定悬浮：下面有了「跟随交流」面板，
    // 页面会往下滚，固定定位会正好压住面板里的按钮。
    button.style.cssText = [
      'flex:0 0 auto', 'padding:7px 14px', 'border-radius:999px', 'cursor:pointer',
      'font-size:12px', 'color:var(--cyan)', 'background:var(--panel-strong)',
      'border:1px solid var(--line)', 'transition:background .15s'
    ].join(';');
    button.addEventListener('mouseenter', function () { button.style.background = 'var(--selection)'; });
    button.addEventListener('mouseleave', function () { button.style.background = 'var(--panel-strong)'; });
    button.addEventListener('click', function () {
      button.disabled = true;
      button.textContent = '正在切换…';
      post('/api/open-boss', {}).then(function (data) {
        if (data.ok) {
          toast(data.launched ? '专用浏览器已启动并切到 BOSS' : '已切到专用浏览器的 BOSS 页面');
        } else {
          toast(data.error || '专用浏览器没有响应');
        }
      }).catch(function (error) {
        toast('切换失败：' + error.message);
      }).then(function () {
        button.disabled = false;
        button.textContent = '在专用浏览器打开 BOSS ↗';
      });
    });
    var head = document.querySelector('#page-overview .page-head');
    (head || document.body).appendChild(button);
    syncBossLink();
  }

  function fillConfig(config) {
    var requirements = document.getElementById('requirements');
    if (requirements && !requirements.value) {
      requirements.value = config.job_requirements || '';
      if (requirements.value) {
        // 不说明来源，用户会以为"我没填怎么就开始了"。
        var hint = document.createElement('div');
        hint.style.cssText = 'font-size:11px;color:var(--muted);margin-top:6px';
        hint.textContent = '已载入上次保存的配置，可直接修改';
        requirements.parentNode.appendChild(hint);
      }
    }
    // 三栏门禁：专业与学历也要回填，否则一保存就把配置清空。
    var filters = config.target_filters || {};
    if (document.querySelectorAll('#skillTags .tag').length === 0) {
      // 关键词以 target_filters.skills 为准：停用某一栏时 prefilter 里的词会被
      // 清空，但这一栏自己的词还留着，不能因此把它从界面上弄丢。
      var skillWords = (filters.skills && filters.skills.length)
        ? filters.skills
        : (config.keywords || []);
      addSkillTags(skillWords);
    }
    if (document.querySelectorAll('#majorTags .tag').length === 0) {
      if (typeof window.addTags === 'function') {
        window.addTags('majorTags', (filters.majors || []).join('，'));
      }
    }
    if ((filters.educations || []).length) {
      document.querySelectorAll('#eduMenu input').forEach(function (box) {
        box.checked = filters.educations.indexOf(box.value) !== -1;
      });
      var eduValue = document.getElementById('eduValue');
      if (eduValue) {
        eduValue.classList.remove('placeholder');
        eduValue.textContent = filters.educations.join('、');
      }
    }

    // 院校层次：档位始终回填（停用只是不生效，别把选过的档位清掉）。
    var gate = config.school_gate || {};
    var tiers = gate.tiers || [];
    document.querySelectorAll('#tierMenu input').forEach(function (box) {
      box.checked = !!box.value && tiers.indexOf(box.value) !== -1;
    });
    if (typeof window.paintTierValue === 'function') window.paintTierValue();
    if (typeof window.syncTierVisibility === 'function') window.syncTierVisibility();

    // 自定义筛选项回填，只填一次，避免重复生成行。
    if ((filters.extra || []).length &&
        document.querySelectorAll('#extraFilters [data-extra]').length === 0 &&
        typeof window.addExtraFilterRow === 'function') {
      filters.extra.forEach(function (item) {
        window.addExtraFilterRow(item.keywords || [], item.enabled !== false);
      });
    }

    // 每栏的启用开关：缺省视为启用，兼容老配置。
    function setToggle(id, on) {
      var box = document.getElementById(id);
      if (box) box.checked = !!on;
    }
    setToggle('skillToggle', filters.skills_enabled !== false);
    setToggle('majorToggle', filters.majors_enabled !== false);
    setToggle('eduToggle', filters.educations_enabled !== false);
    setToggle('schoolToggle', gate.enabled !== false);
    if (typeof window.applyFilterToggles === 'function') window.applyFilterToggles();

    var skipColleague = document.getElementById('skipColleague');
    if (skipColleague && config.skip_colleague !== undefined) {
      skipColleague.checked = !!config.skip_colleague;
    }

    // 「本轮招呼数」以前每次刷新都回到默认 10，用户改过的 50 会被悄悄改掉，
    // 跑起来才发现目标不对。这里按已保存的值回填。
    var roundSize = document.getElementById('roundSize');
    if (roundSize && config.max_greet > 0) roundSize.value = String(config.max_greet);

    var followup = config.followup || {};
    var toggle = document.getElementById('followupToggle');
    var box = document.getElementById('followup');
    if (toggle) toggle.checked = !!followup.enabled;
    if (box && !box.value) box.value = followup.message || '';
    // 光把 checked 设上不会触发 change，页面还停在 HTML 里写死的「关闭」样子：
    // 输入框灰着、不能编辑，看起来就像「跟进话术没了」。这里手动同步一次。
    applyFollowupState(toggle ? toggle.checked : false);
  }

  /** 开关打开/关闭时，输入框的可编辑与置灰状态必须跟着变。 */
  function applyFollowupState(on) {
    var field = document.getElementById('followupField');
    if (field) field.classList.toggle('is-off', !on);
    var box = document.getElementById('followup');
    if (box) box.disabled = !on;
  }

  RC.onStart = function (config) {
    // 暂停时这个按钮显示的是「继续运行」：它应该去恢复当前这一轮，
    // 而不是再发一次 /api/run（后端会回「上一轮还没结束」，点了像没反应）。
    if (lastRunState === 'paused') {
      post('/api/run/resume', {}).then(function (data) {
        if (data && data.ok === false) {
          log('warn', '没有可继续的任务：可能本轮已经结束了');
          RC.setRunState('idle');
          return;
        }
        log('info', '继续运行（配置改动从下一轮开始生效）');
        RC.setRunState('running');
        RC.setConnection(true, '本地脚本：运行中');
        startPolling();
      }).catch(function (error) {
        log('error', '继续失败：' + error.message);
      });
      return false;
    }
    var mode = currentMode();
    var payloadConfig = {};
    Object.keys(config || {}).forEach(function (key) { payloadConfig[key] = config[key]; });
    payloadConfig.mode = mode;
    if (mode === 'simple') {
      // 简易模式不提交 JD：隐藏框里可能还留着上次 AI 模式的内容，
      // 传上去会把它当成新配置再存一遍。
      delete payloadConfig.requirements;
    }
    var payload = {
      limit: (config && config.roundSize) || 10,
      config: payloadConfig,
      demo: false
    };
    log('info', '开始运行：' + (mode === 'simple'
      ? '简易模式（只看关键词）'
      : 'AI 模式') + '，连接 BOSS 页面');
    post('/api/run', payload).then(function (data) {
      // 页面刚刷新、还没轮询到「暂停」时，这里会误发一次新任务；
      // 后端会回「上一轮还没结束」，那就顺势改成恢复。
      if (data && data.ok === false && /没结束/.test(String(data.error || ''))) {
        log('info', '上一轮还在暂停中，改为继续运行');
        post('/api/run/resume', {}).then(function () {
          RC.setRunState('running');
          startPolling();
        });
        return;
      }
      RC.setConnection(true, '本地脚本：运行中');
      startPolling();
    }).catch(function (error) {
      log('error', '启动失败：' + error.message);
      RC.setRunState('idle');
    });
    return false; // 阻止页面内置的演示数据
  };

  RC.onPause = function () {
    post('/api/run/pause').then(function (data) {
      log(data.ok ? 'warn' : 'info', data.ok ? '已暂停，当前这一位处理完后停住' : '当前没有在跑的任务');
      poll();
    }).catch(function (error) { log('error', '暂停失败：' + error.message); });
    return false;
  };

  RC.onResume = function () {
    post('/api/run/resume').then(function () {
      log('info', '继续运行');
      startPolling();
    }).catch(function (error) { log('error', '继续失败：' + error.message); });
    return false;
  };

  RC.onStop = function () {
    // 退出不是瞬间生效：正在看的那一位要读完简历才停得下来（通常十几秒）。
    // 点了先把按钮改成「退出中…」，否则用户会以为没反应，反复去点。
    stopping = true;
    var stopBtn = document.getElementById('stopBtn');
    if (stopBtn) {
      stopBtn.disabled = true;
      stopBtn.textContent = '退出中…';
    }
    log('warn', '正在退出：这一位处理完就停，不会再给新的人发消息');
    post('/api/run/stop').then(function () {
      startPolling();
    }).catch(function (error) {
      stopping = false;
      if (stopBtn) {
        stopBtn.disabled = false;
        stopBtn.textContent = '退出';
      }
      log('error', '退出失败：' + error.message);
    });
    return false;
  };

  function wireSaveConfig() {
    var button = document.getElementById('saveConfigBtn');
    if (!button) return;
    button.addEventListener('click', function () {
      var label = button.textContent;
      button.disabled = true;
      button.textContent = '保存中…';
      post('/api/save-config', RC.getConfig()).then(function (data) {
        if (data && data.ok) {
          toast('筛选配置已保存');
          log('success', '筛选配置已保存');
        } else {
          toast((data && data.error) || '保存失败');
          log('error', '保存失败：' + ((data && data.error) || '未知错误'));
        }
      }).catch(function (error) {
        toast('保存失败：' + error.message);
        log('error', '保存失败：' + error.message);
      }).then(function () {
        button.disabled = false;
        button.textContent = label;
      });
    });
  }

  /* ============================================================
   *  微信跟进：名单匹配 + 话术库
   * ============================================================ */
  var wechatState = { messages: [''], pick_mode: 'random', fixed_index: 1, loaded: false, rows: [], done: [], skipped: [], allRows: [] };

  function wechatMessages() {
    return wechatState.messages
      .map(function (item) { return String(item || '').trim(); })
      .filter(Boolean);
  }

  function buildMessageCard(text, index) {
    var card = document.createElement('div');
    card.className = 'msg-card';

    var head = document.createElement('div');
    head.className = 'msg-head';

    var label = document.createElement('span');
    label.className = 'msg-index';
    label.textContent = '第 ' + (index + 1) + ' 条';

    var remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'msg-del';
    remove.textContent = '删除';
    remove.addEventListener('click', function () {
      wechatState.messages.splice(index, 1);
      if (!wechatState.messages.length) wechatState.messages.push('');
      renderWechatMessages();
    });

    head.appendChild(label);
    head.appendChild(remove);

    var area = document.createElement('textarea');
    area.rows = 3;
    area.placeholder = '例如：之前聊过，方便加个微信吗？我这边在看的岗位方向是……';
    area.value = text || '';
    area.addEventListener('input', function () {
      wechatState.messages[index] = area.value;
      updateWechatHint();
    });

    card.appendChild(head);
    card.appendChild(area);
    return card;
  }

  function renderWechatMessages() {
    var host = document.getElementById('messageList');
    if (!host) return;
    host.innerHTML = '';
    if (!wechatState.messages.length) wechatState.messages = [''];
    wechatState.messages.forEach(function (text, index) {
      host.appendChild(buildMessageCard(text, index));
    });
    updateWechatHint();
  }

  function sampleSequence(total, count) {
    var out = [];
    for (var i = 0; i < count; i += 1) {
      out.push(1 + Math.floor(Math.random() * total));
    }
    return out.join('、');
  }

  function updateWechatHint() {
    var messages = wechatMessages();
    var modeNode = document.querySelector('input[name="pickMode"]:checked');
    var isFixed = !!(modeNode && modeNode.value === 'fixed');

    var wrap = document.getElementById('fixedWrap');
    if (wrap) wrap.classList.toggle('show', isFixed);

    var fixedInput = document.getElementById('fixedIndex');
    if (fixedInput) {
      var max = Math.max(1, messages.length);
      fixedInput.max = String(max);
      var value = parseInt(fixedInput.value, 10) || 1;
      if (value > max) fixedInput.value = String(max);
      else if (value < 1) fixedInput.value = '1';
    }

    var hint = document.getElementById('pickHint');
    if (!hint) return;
    if (!messages.length) {
      hint.textContent = '还没有话术。至少写一条，才能保存。';
      return;
    }
    if (isFixed) {
      var index = parseInt((fixedInput || {}).value, 10) || 1;
      hint.textContent = '固定：每次都发第 ' + index + ' 条（共 ' + messages.length +
        ' 条）。想先拿一两条试水，用这个。';
      return;
    }
    if (messages.length === 1) {
      hint.textContent = '只有一条话术，随机等于固定。';
      return;
    }
    hint.textContent = '随机：每人从 ' + messages.length + ' 条里抽一条，比如 ' +
      sampleSequence(messages.length, 6) + '…  多写几条，收到的人不会撞同一句。';
  }

  function readWechatForm() {
    var modeNode = document.querySelector('input[name="pickMode"]:checked');
    var messages = wechatMessages();
    var fixedInput = document.getElementById('fixedIndex');
    var fixed = parseInt((fixedInput || {}).value, 10) || 1;
    if (fixed < 1) fixed = 1;
    if (messages.length && fixed > messages.length) fixed = messages.length;

    var payload = {
      messages: messages,
      pick_mode: modeNode && modeNode.value === 'fixed' ? 'fixed' : 'random',
      fixed_index: fixed,
      enabled: messages.length > 0
    };
    // 「每天最多」已经不在页面上（改成进度了），没有这个输入框就别把已存的值覆盖掉。
    var limitInput = document.getElementById('wechatDailyLimit');
    if (limitInput) {
      var limit = parseInt(limitInput.value, 10) || 25;
      payload.daily_limit = Math.min(100, Math.max(1, limit));
    }
    return payload;
  }

  function describeWechat(payload) {
    if (payload.pick_mode === 'fixed') return '固定发第 ' + payload.fixed_index + ' 条';
    if (payload.messages.length <= 1) return '只有一条，等于固定';
    return '随机 ' + payload.messages.length + ' 选 1';
  }

  function fillWechatForm(config) {
    var data = config || {};
    var messages = Array.isArray(data.messages) ? data.messages.slice() : [];
    wechatState.messages = messages.length ? messages : [''];
    wechatState.pick_mode = data.pick_mode === 'fixed' ? 'fixed' : 'random';
    wechatState.fixed_index = data.fixed_index || 1;

    Array.prototype.slice.call(document.querySelectorAll('input[name="pickMode"]'))
      .forEach(function (radio) { radio.checked = radio.value === wechatState.pick_mode; });

    var fixedInput = document.getElementById('fixedIndex');
    if (fixedInput) fixedInput.value = String(wechatState.fixed_index);
    var limitInput = document.getElementById('wechatDailyLimit');
    if (limitInput && data.daily_limit) limitInput.value = String(data.daily_limit);

    var gap = Array.isArray(data.gap_seconds) ? data.gap_seconds : [3, 6];
    var gapMin = document.getElementById('wechatGapMin');
    var gapMax = document.getElementById('wechatGapMax');
    if (gapMin) gapMin.value = String(gap[0] || 3);
    if (gapMax) gapMax.value = String(gap[1] || 6);

    renderWechatMessages();
  }

  /** 后端还没重启时 /api/wechat 会 404，这时要说清楚原因，别只报错误码。 */
  function wechatError(prefix, error) {
    var text = String((error && error.message) || '');
    if (text.indexOf('404') !== -1) {
      log('warn', prefix + '：服务还是旧版本，重启后才能用（系统日志页右上角「停止服务」→ 双击桌面图标）');
      return;
    }
    log('warn', prefix + '：' + text);
  }

  function loadWechat(force) {
    if (wechatState.loaded && !force) return;
    api('/api/wechat').then(function (data) {
      var progress = (data || {}).progress || {};
      fillWechatForm((data || {}).config || {});
      restoreWechatPath(progress);
      renderWechatProgress(progress);
      // 上次匹配的名单也读回来：进度写着 66 人，下面的表却是空的会很怪。
      var last = (data || {}).last;
      if (data && Array.isArray(data.done)) wechatState.done = data.done;
      if (data && Array.isArray(data.skipped)) wechatState.skipped = data.skipped;
      if (last && last.rows && last.rows.length) renderWechatMatch(last);
      if (((data || {}).run || {}).running) pollWechatRun();
      wechatState.loaded = true;
    }).catch(function (error) {
      wechatError('微信跟进设置读取失败', error);
    });
  }

  function saveWechat() {
    var payload = readWechatForm();
    if (!payload.messages.length) {
      log('warn', '至少要写一条话术');
      toast('请先写一条完整话术再保存。');
      return;
    }
    post('/api/wechat/config', payload).then(function () {
      log('info', '微信跟进设置已保存（' + describeWechat(payload) + '）');
    }).catch(function (error) {
      wechatError('保存失败', error);
    });
  }

  /** 手机号只显示前后几位：核对时认后四位就够，页面没必要铺全号。 */
  function maskPhone(phone) {
    var digits = String(phone || '').replace(/\D/g, '');
    if (digits.length < 7) return '—';
    return digits.slice(0, 3) + '****' + digits.slice(-4);
  }

  /** 进度四格：总共 / 已完成 / 剩余 / 未完成，加起来等于总共。 */
  function renderWechatProgress(progress) {
    var data = progress || {};
    var map = {
      wechatTotal: data.total,
      wechatDone: data.done,
      wechatPending: data.pending,
      wechatBlocked: data.blocked
    };
    Object.keys(map).forEach(function (id) {
      var node = document.getElementById(id);
      if (node) node.textContent = String(Number(map[id]) || 0);
    });
    var fileNode = document.getElementById('wechatProgressFile');
    if (fileNode) {
      fileNode.textContent = data.file
        ? data.file + (data.updated ? ' · ' + data.updated : '')
        : '还没读名单';
    }

    // 数字从哪来：哪张表、多少行、读到多少人、缓存在本机哪个文件。
    var source = document.getElementById('wechatProgressSource');
    if (!source) return;
    if (!Number(data.total)) {
      source.textContent = '还没读名单：先在 ① 里把表格读进来，这里才会出现人数。';
      source.removeAttribute('title');
      return;
    }
    var shape = data.rows
      ? String(data.rows) + ' 行 → ' + data.total + ' 个姓名'
      : String(data.total) + ' 人';
    if (data.sheet) shape += '（工作表「' + data.sheet + '」）';
    source.textContent = '来源：' + (data.file || '名单表格') + ' · ' + shape +
      ' · 这份数只存在本机 data/wechat_progress.json，换表重新匹配就会覆盖';
    source.title = data.path || '';
  }

  /** 页面刚打开时把上次匹配的表格路径填回去，省得再去翻下载文件夹。 */
  function restoreWechatPath(progress) {
    var input = document.getElementById('wechatPath');
    var path = (progress || {}).path;
    if (!input || !path || input.value.trim()) return;
    input.value = path;
  }

  /** 匹配提示：成功说清楚从哪张表哪一列读到多少，失败直接把原因写在框下面。 */
  function setMatchHint(text, isError) {
    var hint = document.getElementById('wechatMatchHint');
    if (!hint) return;
    hint.textContent = text || '';
    hint.classList.toggle('error', !!isError);
  }

  function wechatMatchSummary(data) {
    var parsed = data.parsed || {};
    var parts = [];
    if (parsed.file) parts.push(parsed.file);
    if (parsed.sheet) parts.push('工作表「' + parsed.sheet + '」');
    if (parsed.header) parts.push('「' + parsed.header + '」列');
    var where = parts.length ? '从 ' + parts.join(' · ') + ' 读到 ' : '读到 ';
    var skipped = parsed.skipped ? '（跳过 ' + parsed.skipped + ' 个非人名）' : '';
    var phones = parsed.phones ? ' · ' + parsed.phones + ' 个手机号' : '';
    return where + data.total + ' 个姓名' + phones + skipped +
      ' → 全部进待跟进，运行时按姓名和手机号在 BOSS 里找人。';
  }

  /** 一行名单：姓名 / 手机号 / 备注。能不能找到人，是运行时的事，这里不预判。 */
  function buildMatchRow(row) {
    var tr = document.createElement('tr');

    var nameCell = document.createElement('td');
    nameCell.className = 'name-cell';
    var strong = document.createElement('strong');
    strong.textContent = row.raw || row.name || '';
    nameCell.appendChild(strong);
    tr.appendChild(nameCell);

    var phoneCell = document.createElement('td');
    phoneCell.className = 'cell-status';
    phoneCell.textContent = maskPhone(row.phone);
    if (row.phone) phoneCell.title = row.phone;
    tr.appendChild(phoneCell);

    var noteCell = document.createElement('td');
    noteCell.className = 'cell-status';
    var note = rowNote(row);
    noteCell.textContent = note.length > 50 ? note.slice(0, 50) + '…' : note;
    if (note.length > 50) noteCell.title = note;
    tr.appendChild(noteCell);

    // 删掉：只是不给他发，表格本身不动，随时能恢复。
    var delCell = document.createElement('td');
    delCell.className = 'cell-del';
    var del = document.createElement('button');
    del.type = 'button';
    del.className = 'row-del';
    del.textContent = '×';
    del.title = '从名单里删掉，不会再给他发';
    del.addEventListener('click', function () { removeWechatRow(row.raw || row.name, del); });
    delCell.appendChild(del);
    tr.appendChild(delCell);

    return tr;
  }

  /** 按「全部行 − 删掉的人」重画表格；备注列没人用时收起来。 */
  function paintWechatRows() {
    var wrap = document.getElementById('wechatMatchWrap');
    var body = document.getElementById('wechatMatchBody');
    if (!wrap || !body) return;
    var all = wechatState.allRows || [];
    var skipped = wechatState.skipped || [];
    var rows = all.filter(function (row) { return skipped.indexOf(row.raw || row.name) < 0; });

    body.innerHTML = '';
    rows.forEach(function (row) { body.appendChild(buildMatchRow(row)); });
    wrap.style.display = rows.length ? '' : 'none';
    wrap.classList.toggle('hide-note', !rows.some(function (row) { return !!rowNote(row); }));

    wechatState.rows = rows.map(function (row) { return row.raw || row.name; }).filter(Boolean);
    var gone = all.length - rows.length;
    var count = document.getElementById('wechatListCount');
    if (count) {
      count.textContent = '表里 ' + rows.length + ' 人' +
        (gone ? '（已删 ' + gone + ' 人，不会发）' : '，全部在待跟进里。');
    }
    var restore = document.getElementById('wechatRestoreBtn');
    if (restore) restore.style.display = gone ? '' : 'none';
    var foot = document.getElementById('wechatListFoot');
    if (foot) foot.style.display = all.length ? '' : 'none';
  }

  function removeWechatRow(name, button) {
    if (!name) return;
    if (button) button.disabled = true;
    post('/api/wechat/skip', { name: name }).then(function (data) {
      if (!data || !data.ok) {
        if (button) button.disabled = false;
        return;
      }
      wechatState.skipped = data.skipped || wechatState.skipped.concat([name]);
      paintWechatRows();
      renderWechatProgress((data || {}).progress || {});
      log('info', '已从名单删掉 ' + name + '，之后不会给他发');
    }).catch(function (error) {
      if (button) button.disabled = false;
      log('warn', '删除失败：' + (error && error.message ? error.message : '请求没发出去'));
    });
  }

  function restoreWechatRows() {
    post('/api/wechat/skip-clear', {}).then(function (data) {
      if (!data || !data.ok) return;
      wechatState.skipped = [];
      paintWechatRows();
      renderWechatProgress((data || {}).progress || {});
      log('info', '已恢复被删掉的名单成员');
    }).catch(function (error) {
      log('warn', '恢复失败：' + (error && error.message ? error.message : '请求没发出去'));
    });
  }

  /** 备注只说「要注意什么」：发没发过、是不是脱敏名。 */
  function rowNote(row) {
    var name = row.raw || row.name;
    if (wechatState.done.indexOf(name) >= 0) return '已发过话术';
    return row.note || '';
  }

  function renderWechatMatch(data) {
    var wrap = document.getElementById('wechatMatchWrap');
    var body = document.getElementById('wechatMatchBody');
    if (!wrap || !body) return;

    wechatState.done = Array.isArray(data.done) ? data.done : wechatState.done;
    if (Array.isArray(data.skipped)) wechatState.skipped = data.skipped;
    wechatState.allRows = data.rows || [];
    paintWechatRows();

    renderWechatProgress(data.progress || {});
    if (data.restored) {
      setMatchHint(
        '这是上次读到的名单（' + ((data.progress || {}).file || '名单表格') +
          '）；换了表格就点「读取名单」重来一遍。',
        false
      );
    } else {
      setMatchHint(wechatMatchSummary(data), false);
    }
    // 只写了文件名也能找到：把真实路径回填，免得用户以为用错了文件。
    var input = document.getElementById('wechatPath');
    if (input && data.resolved && data.resolved !== input.value) {
      input.value = data.resolved;
    }
  }

  function matchWechat() {
    var input = document.getElementById('wechatPath');
    var path = input ? input.value.trim() : '';
    if (!path) {
      log('warn', '请先填表格路径');
      setMatchHint('请先填写名单文件路径。', true);
      return;
    }
    var button = document.getElementById('wechatMatchBtn');
    var label = button ? button.textContent : '读取名单';
    if (button) { button.disabled = true; button.textContent = '读取中…'; }

    setMatchHint('正在读表…', false);
    post('/api/wechat/match', { path: path }).then(function (data) {
      if (!data || data.ok === false) {
        var reason = (data && data.error) || '未知原因';
        setMatchHint('没有读到名单：' + reason, true);
        log('warn', '读取失败：' + reason);
        return;
      }
      renderWechatMatch(data);
      log('info', '名单读取完成：' + data.total + ' 个姓名，全部进待跟进');
    }).catch(function (error) {
      setMatchHint('读取失败：' + (error && error.message ? error.message : '请求没发出去'), true);
      wechatError('读取失败', error);
    }).then(function () {
      if (button) { button.disabled = false; button.textContent = label; }
    });
  }

  /** 开一批：本批最多发几个人，跑的时候每 2 秒回来看一次进度。 */
  var wechatRunTimer = null;
  var wechatRunRunning = false;
  var wechatRiskTick = 0;

  function startWechatRun() {
    var button = document.getElementById('wechatStartBtn');
    var batch = document.getElementById('wechatBatch');
    var limit = Math.min(50, Math.max(1, parseInt(batch && batch.value, 10) || 5));
    if (batch) batch.value = String(limit);
    var gapMin = document.getElementById('wechatGapMin');
    var gapMax = document.getElementById('wechatGapMax');
    var low = Math.min(600, Math.max(1, parseInt(gapMin && gapMin.value, 10) || 3));
    var high = Math.min(600, Math.max(1, parseInt(gapMax && gapMax.value, 10) || 6));
    if (gapMin) gapMin.value = String(Math.min(low, high));
    if (gapMax) gapMax.value = String(Math.max(low, high));
    if (button) { button.disabled = true; button.textContent = '正在跑…'; }
    var hint = document.getElementById('wechatRunHint');
    if (hint) hint.textContent = '正在开跑…';
    post('/api/wechat/start', { limit: limit, gap_seconds: [Math.min(low, high), Math.max(low, high)] }).then(function (data) {
      if (!data || !data.ok) {
        if (button) { button.disabled = false; button.textContent = '开始跟进'; }
        if (hint) hint.textContent = (data && data.error) || '没能开始';
        log('warn', '跟随交流没能开始：' + ((data && data.error) || '未知原因'));
        return;
      }
      log('info', '跟随交流开始，本批最多 ' + limit + ' 人');
      pollWechatRun();
    }).catch(function (error) {
      if (button) { button.disabled = false; button.textContent = '开始跟进'; }
      if (hint) hint.textContent = '启动失败：' + (error && error.message ? error.message : '请求没发出去');
    });
  }

  function toggleWechatPause() {
    var button = document.getElementById('wechatPauseBtn');
    var paused = button && button.textContent === '继续';
    var path = paused ? '/api/wechat/resume' : '/api/wechat/pause';
    if (button) button.disabled = true;
    post(path, {}).then(function (data) {
      if (button) button.disabled = false;
      if (!data || !data.ok) {
        log('warn', '暂停/继续没生效：' + ((data && data.error) || '未知原因'));
        return;
      }
      if (button) button.textContent = paused ? '暂停' : '继续';
      var hint = document.getElementById('wechatRunHint');
      if (hint) hint.textContent = paused ? '正在继续…' : '已暂停，当前这位发完就停住';
      log(paused ? 'info' : 'warn', paused ? '跟随交流继续' : '跟随交流已暂停');
    }).catch(function () {
      if (button) button.disabled = false;
      log('warn', '暂停请求没发出去');
    });
  }

  function stopWechatRun() {
    var button = document.getElementById('wechatStopBtn');
    if (button) button.disabled = true;
    post('/api/wechat/stop', {}).then(function (data) {
      if (button) button.disabled = false;
      if (!data || !data.ok) {
        log('warn', '停止没生效：' + ((data && data.error) || '未知原因'));
        return;
      }
      log('warn', '已请求停止，当前这位处理完就收尾');
    }).catch(function () {
      if (button) button.disabled = false;
      log('warn', '停止请求没发出去');
    });
  }

  function clearWechatList() {
    if (wechatRunRunning) { log('warn', '正在跑，先停下再清空'); return; }
    if (!window.confirm('清空名单？表格、进度、删除标记和运行日志都会归零，话术保留。')) return;
    var button = document.getElementById('wechatClearBtn');
    if (button) button.disabled = true;
    post('/api/wechat/clear', {}).then(function (data) {
      if (button) button.disabled = false;
      if (!data || !data.ok) {
        log('warn', '清空失败：' + ((data && data.error) || '未知原因'));
        return;
      }
      wechatState.allRows = [];
      wechatState.skipped = [];
      paintWechatRows();
      renderWechatProgress(data.progress || {});
      var pathInput = document.getElementById('wechatPath');
      if (pathInput) pathInput.value = '';
      var hint = document.getElementById('wechatRunHint');
      if (hint) hint.textContent = '名单已清空，重新读一份表格就能开跑。';
      log('warn', '名单已清空，话术没动');
    }).catch(function () {
      if (button) button.disabled = false;
      log('warn', '清空请求没发出去');
    });
  }

  function pollWechatRun() {
    if (wechatRunTimer) clearTimeout(wechatRunTimer);
    api('/api/wechat').then(function (data) {
      var run = (data || {}).run || {};
      renderWechatProgress((data || {}).progress || {});
      var hint = document.getElementById('wechatRunHint');
      var paused = !!run.paused;
      var startBtn = document.getElementById('wechatStartBtn');
      var pauseBtn = document.getElementById('wechatPauseBtn');
      var stopBtn = document.getElementById('wechatStopBtn');
      if (startBtn) startBtn.style.display = run.running ? 'none' : '';
      if (pauseBtn) {
        pauseBtn.style.display = run.running ? '' : 'none';
        if (!paused) pauseBtn.textContent = '暂停';
        else pauseBtn.textContent = '继续';
      }
      if (stopBtn) stopBtn.style.display = run.running ? '' : 'none';
      if (hint) {
        if (run.running && paused) {
          hint.textContent = '已暂停 · 已处理 ' + (run.done || 0) + '/' + (run.limit || 0) +
            (run.last ? ' · 刚处理 ' + run.last : '');
        } else if (run.running) {
          hint.textContent = '正在跑 ' + (run.done || 0) + '/' + (run.limit || 0) +
            (run.last ? ' · 刚处理 ' + run.last : '');
        } else if (run.error) {
          hint.textContent = '出错了：' + run.error;
        } else if (run.done) {
          hint.textContent = '上一批处理了 ' + run.done + ' 人';
        } else {
          hint.textContent = '先小批量试，确认没问题再放开。';
        }
      }
      if (run.running) {
        wechatRunRunning = true;
        if (++wechatRiskTick % 2 === 0) watchRisk();
        wechatRunTimer = setTimeout(pollWechatRun, 2000);
        return;
      }
      var button = document.getElementById('wechatStartBtn');
      if (button) { button.disabled = false; button.textContent = '开始跟进'; }
      // 刚跑完这一批：把名单重画一遍，刚发过的人会在备注里标出来。
      if (wechatRunRunning) {
        wechatRunRunning = false;
        loadWechat(true);
      }
    }).catch(function () {
      wechatRunTimer = setTimeout(pollWechatRun, 3000);
    });
  }

  /**
   * 允许把表格直接拖进来。
   *
   * 浏览器出于安全只给文件名、不给绝对路径，所以这里只取名字，交给后端去
   * 「下载 / 桌面 / 文档 / 项目目录」里找——比让人手打一长串路径省事。
   */
  /** 老浏览器 / 非安全上下文里 navigator.clipboard 用不了，退回 textarea。 */
  function fallbackCopy(text) {
    var area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    try { document.execCommand('copy'); } catch (error) { /* 复制失败也不影响主流程 */ }
    document.body.removeChild(area);
  }

  function wireWechatDrop(input) {
    input.addEventListener('dragover', function (event) {
      event.preventDefault();
      input.style.borderColor = 'rgba(92, 231, 175, .6)';
    });
    input.addEventListener('dragleave', function () {
      input.style.borderColor = '';
    });
    input.addEventListener('drop', function (event) {
      event.preventDefault();
      input.style.borderColor = '';
      var files = event.dataTransfer && event.dataTransfer.files;
      if (!files || !files.length) return;
      input.value = files[0].name;
      log('info', '收到表格：' + files[0].name + '，正在读…');
      matchWechat();
    });
  }

  function wireWechat() {
    var addButton = document.getElementById('addMessageBtn');
    if (addButton) {
      addButton.addEventListener('click', function () {
        if (wechatState.messages.length >= 12) {
          log('warn', '最多 12 条话术，再多也轮不过来');
          return;
        }
        wechatState.messages.push('');
        renderWechatMessages();
        var areas = document.querySelectorAll('#messageList textarea');
        if (areas.length) areas[areas.length - 1].focus();
      });
    }

    var saveButton = document.getElementById('saveWechatBtn');
    if (saveButton) saveButton.addEventListener('click', saveWechat);

    var copyButton = document.getElementById('copyAllBtn');
    if (copyButton) {
      copyButton.addEventListener('click', function () {
        var names = wechatState.rows || [];
        if (!names.length) return;
        var text = names.join('\n');
        var done = function () {
          copyButton.textContent = '已复制 ' + names.length + ' 个';
          setTimeout(function () { copyButton.textContent = '复制全部姓名'; }, 2000);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done).catch(function () { fallbackCopy(text); done(); });
        } else {
          fallbackCopy(text);
          done();
        }
      });
    }

    var matchButton = document.getElementById('wechatMatchBtn');
    if (matchButton) matchButton.addEventListener('click', matchWechat);

    var startButton = document.getElementById('wechatStartBtn');
    if (startButton) startButton.addEventListener('click', startWechatRun);

    var pauseButton = document.getElementById('wechatPauseBtn');
    if (pauseButton) pauseButton.addEventListener('click', toggleWechatPause);

    var stopButton = document.getElementById('wechatStopBtn');
    if (stopButton) stopButton.addEventListener('click', stopWechatRun);

    var clearButton = document.getElementById('wechatClearBtn');
    if (clearButton) clearButton.addEventListener('click', clearWechatList);

    // 简历投递：选择文件和创建分析任务分开。只记任务编号，便于刷新后继续查看。
    var resumeButton = document.getElementById('deliverResumeBtn');
    var resumeFile = document.getElementById('deliverResumeFile');
    var resumeName = document.getElementById('deliverResumeName');
    var analyzeButton = document.getElementById('deliverAnalyzeBtn');
    var analysisStatus = document.getElementById('deliverAnalysisStatus');
    var ANALYSIS_PATH = '/api/deliver/analysis';
    var ANALYSIS_KEY = 'rc.deliver.analysis.id';
    var analysisId = '';
    var activeAnalysis = null;
    var reviewPanel = document.getElementById('deliverReviewSuggestions');
    var reviewOptions = document.getElementById('deliverReviewOptions');
    var analysisTimer = null;
    var resumeAwaitingUpload = false;
    var resumeUploading = false;

    // 简历投递：关键词 + 筛选条件。页面保存到 config/job_seeker.json，脚本读同一份文件，
    // 不再像早前那样只活在前端（那种填了等于没填）。
    var KW_FOLD_KEY = 'rc.deliver.keywords.folded';
    // 方向概括求职主线，搜索词供平台实际检索，关键词是判断 JD 时逐条对照的锚点。
    var DEFAULT_DIRECTIONS = [];
    var DEFAULT_SEARCH_TERMS = [];
    var DEFAULT_KEYWORDS = [];

    var keywordPanel = document.getElementById('deliverDirectionPanel');
    var keywordToggle = document.getElementById('deliverKeywordToggle');
    var deliverStateDot = document.getElementById('deliverStateDot');
    var deliverSaveState = document.getElementById('deliverSaveState');
    var deliverSaveBtn = document.getElementById('deliverSaveBtn');
    var deliverRestoreBtn = document.getElementById('deliverRestoreBtn');
    var deliverClearDirectionsBtn = document.getElementById('deliverClearDirectionsBtn');
    var deliverHint = document.getElementById('deliverHint');

    // 方向有没有改过：没保存就不让开始抓，免得拿旧参数跑一轮。
    var dirty = false;
    var savedOnce = false;
    // 自动保存：停手约 1 秒写一次；AI 建议还没确认时不写（那一版是草稿）。
    var autoSaveTimer = null;
    var autoSaveRequest = null;
    var manualSaveRequest = null;

    function markDirty() {
      dirty = true;
      if (deliverHint) deliverHint.textContent = pauseAutoSave()
        ? analysisStartReason()
        : '改动会在停手后自动保存。';
      syncState();
      scheduleAutoSave();
    }

    function analysisPending() {
      if (!activeAnalysis) return false;
      if (['ready', 'review_ready', 'review_failed'].includes(activeAnalysis.status)) return true;
      if (activeAnalysis.status !== 'confirmed') return false;
      var previous = activeAnalysis.config;
      if (!previous) return true;
      // 旧简历没有单列搜索词时，页面用已确认的方向回填。
      var previousTerms = Array.isArray(previous.search_terms) ? previous.search_terms : previous.directions;
      var current = collectDeliverConfig();
      return previous.combined_query !== current.combined_query ||
        JSON.stringify(previous.directions) !== JSON.stringify(current.directions) ||
        JSON.stringify(previousTerms) !== JSON.stringify(current.search_terms) ||
        JSON.stringify(previous.keywords) !== JSON.stringify(current.keywords);
    }

    function analysisStartReason() {
      if (resumeAwaitingUpload) return '先分析新选的简历，再确认方向。';
      if (activeAnalysis && activeAnalysis.status === 'review_ready') return '请选择补充方向，再次保存后即可开始抓取。';
      if (activeAnalysis && activeAnalysis.status === 'review_failed') return '方向复核未完成，点保存可重新复核。';
      if (reviewInProgress()) return '正在复核新增技能是否带来新的找岗方向。';
      if (analysisPending()) return '先点「确认并保存找岗配置」，再开始抓取。';
      if (activeAnalysis && activeAnalysis.status === 'confirmed') {
        // 城市不再预填：空着就搜不出目标岗位，先让他自己填一个。
        var cityInput = document.getElementById('deliverCity');
        if (cityInput && !cityInput.value.trim()) return '先在上面「城市」里填一个城市，再开始抓取。';
        return '';
      }
      if (analysisInProgress()) {
        return '简历正在等待或进行 AI 分析，完成后请确认方向。';
      }
      if (analysisId && !activeAnalysis) return '正在读取已选简历的分析，请稍等。';
      return '先选择简历，完成 AI 分析并确认方向。';
    }

    function clockLabel() {
      var now = new Date();
      function pad(n) { return (n < 10 ? '0' : '') + n; }
      return pad(now.getHours()) + ':' + pad(now.getMinutes()) + ':' + pad(now.getSeconds());
    }

    function scheduleAutoSave() {
      clearTimeout(autoSaveTimer);
      // AI 建议还没确认：这时候落盘等于替用户把草稿定了，必须等他点确认。
      if (pauseAutoSave()) return;
      autoSaveTimer = setTimeout(function () { autoSaveNow(); }, 900);
    }

    function pauseAutoSave() {
      return resumeAwaitingUpload || resumeUploading || (analysisId && !activeAnalysis) || analysisPending() || analysisInProgress();
    }

    function analysisInProgress() {
      return !!(activeAnalysis && (activeAnalysis.status === 'pending' || activeAnalysis.status === 'processing' || reviewInProgress()));
    }

    function reviewInProgress() {
      return !!(activeAnalysis && ['review_pending', 'review_processing'].includes(activeAnalysis.status));
    }

    // 返回 Promise<boolean>：true 表示「草稿已经落盘」。
    function autoSaveNow() {
      if (!dirty || pauseAutoSave()) return Promise.resolve(false);
      if (autoSaveRequest) {
        // 上一笔还没回来，等它落地后再补一次，别并发写同一个文件。
        scheduleAutoSave();
        return Promise.resolve(false);
      }
      var config = collectDeliverConfig();
      var failed = false;
      autoSaveRequest = post('/api/deliver/config', config).then(function (data) {
        if (!data || !data.ok) throw new Error((data && data.error) || '服务没接受这份配置');
        // 保存期间又改了：内容留着，状态还是「待保存」，下一轮会再存一次。
        var editedDuringSave = JSON.stringify(collectDeliverConfig()) !== JSON.stringify(config);
        dirty = editedDuringSave;
        savedOnce = true;
        syncState();
        if (!editedDuringSave && deliverHint && Date.now() >= (deliverHint._holdUntil || 0)) {
          deliverHint.textContent = '已自动保存 · ' + clockLabel() + '，脚本下次运行就用这份配置。';
        }
        return true;
      }).catch(function (error) {
        failed = true;
        var reason = error && error.message ? error.message : String(error);
        if (deliverHint) deliverHint.textContent = '自动保存失败：' + reason + '（服务没开？）';
        return false;
      }).finally(function () {
        autoSaveRequest = null;
        // 失败就不自动重试，否则服务没开时会每 900ms 打一次。
        if (!failed && dirty) scheduleAutoSave();
      });
      return autoSaveRequest;
    }

    function setFolded(folded) {
      if (!keywordPanel) return;
      keywordPanel.classList.toggle('collapsed', !!folded);
      if (keywordToggle) keywordToggle.setAttribute('aria-expanded', folded ? 'false' : 'true');
      try {
        window.localStorage.setItem(KW_FOLD_KEY, folded ? '1' : '0');
      } catch (error) {
        // 存不下就每次展开，不影响功能
      }
    }

    function syncState() {
      var dirs = typeof directionEditor !== 'undefined' ? directionEditor.get().length : 0;
      var terms = typeof searchTermEditor !== 'undefined' ? searchTermEditor.get().length : 0;
      var words = typeof keywordEditor !== 'undefined' ? keywordEditor.get().length : 0;
      if (deliverStateDot) {
        deliverStateDot.classList.toggle('dirty', !!dirty);
        deliverStateDot.classList.toggle('saved', !dirty && savedOnce);
        deliverStateDot.classList.remove('failed');
      }
      if (deliverSaveState) {
        if (activeAnalysis && activeAnalysis.direction_review) {
          deliverSaveState.textContent = analysisStartReason();
        } else if (analysisPending()) {
          deliverSaveState.textContent = '方向、搜索词和关键词 · 等你确认';
        } else if (dirty) {
          deliverSaveState.textContent = '有改动 · ' + dirs + ' 方向 · ' + terms + ' 搜索词 · ' + words + ' 关键词 · 待保存';
        } else if (savedOnce) {
          deliverSaveState.textContent = analysisStartReason() ? '配置已保存 · 等待确认简历方向' : '已保存 · 可以开始抓取';
        } else {
          deliverSaveState.textContent = 'AI 建议 · 等你确认';
        }
      }
      var startBtn = document.getElementById('deliverStartBtn');
      if (startBtn) startBtn.title = analysisStartReason() || (dirty ? '改动还没落盘，点开始会先保存' : '');
    }

    // 三类标签都可增删；方向给人看，搜索词供平台检索，关键词用于 JD 匹配。
    // 长度分开限制：方向 40、搜索词 30、关键词 20。
    function createChipEditor(chipsId, inputId, addId, initial, emptyText, maxLen) {
      var limit = maxLen || 20;
      var chips = document.getElementById(chipsId);
      var input = document.getElementById(inputId);
      var addBtn = document.getElementById(addId);
      var items = (initial || []).slice();

      function paint() {
        if (!chips) return;
        chips.textContent = '';
        if (!items.length) {
          var empty = document.createElement('div');
          empty.className = 'kw-empty';
          empty.textContent = emptyText;
          chips.appendChild(empty);
          return;
        }
        items.forEach(function (word) {
          var chip = document.createElement('span');
          chip.className = 'kw-chip';
          var label = document.createElement('span');
          label.textContent = word;
          var remove = document.createElement('button');
          remove.type = 'button';
          remove.className = 'kw-del';
          remove.title = '删掉「' + word + '」';
          remove.textContent = '×';
          remove.addEventListener('click', function () {
            items = items.filter(function (item) { return item !== word; });
            paint();
            markDirty();
            syncState();
          });
          chip.appendChild(label);
          chip.appendChild(remove);
          chips.appendChild(chip);
        });
      }

      function add() {
        if (!input) return;
        var word = (input.value || '').trim().slice(0, limit);
        if (!word) return;
        var duplicated = items.some(function (item) { return item.toLowerCase() === word.toLowerCase(); });
        if (!duplicated) {
          items.push(word);
          paint();
          markDirty();
          syncState();
        }
        input.value = '';
        input.focus();
      }

      function set(next) {
        items = Array.isArray(next) ? next.slice() : [];
        paint();
        syncState();
      }

      if (addBtn) addBtn.addEventListener('click', add);
      if (input) {
        input.addEventListener('keydown', function (event) {
          if (event.key === 'Enter') { event.preventDefault(); add(); }
        });
      }
      paint();

      return { get: function () { return items.slice(); }, set: set, paint: paint };
    }

    var directionEditor = createChipEditor(
      'deliverDirectionChips', 'deliverDirectionInput', null,
      DEFAULT_DIRECTIONS, '还没有方向，加一个', 40
    );
    var searchTermEditor = createChipEditor(
      'deliverSearchTermChips', 'deliverSearchTermInput', null,
      DEFAULT_SEARCH_TERMS, '还没有搜索词，加一个', 30
    );
    var keywordEditor = createChipEditor(
      'deliverKeywordChips', 'deliverKeywordInput', null,
      DEFAULT_KEYWORDS, '还没有关键词，加一个', 20
    );
    syncState();

    // 两个多选控件共用交互；选中顺序保留给平台执行端。
    var deliverSelects = [];
    function createDeliverMultiSelect(id, options) {
      var root = document.getElementById(id);
      if (!root) return null;
      var trigger = root.querySelector('.ms-control');
      var menu = root.querySelector('.ms-menu');
      var summary = root.querySelector('.ms-value');
      var count = root.querySelector('.ms-count');
      var checks = [].slice.call(root.querySelectorAll('input[type="checkbox"]'));
      var selected = [];
      var api;

      function setOpen(open, focusIndex) {
        root.classList.toggle('open', !!open);
        menu.hidden = !open;
        trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) {
          deliverSelects.forEach(function (other) { if (other !== api) other.close(); });
          if (typeof focusIndex === 'number' && checks.length) checks[focusIndex].focus();
        }
      }

      function set(values) {
        selected = (Array.isArray(values) ? values : []).filter(function (value, index, list) {
          return Object.prototype.hasOwnProperty.call(options.labels, value) && list.indexOf(value) === index;
        });
        // 单选：不管调用方传进来几个，都只留第一个。
        if (options.single) selected = selected.slice(0, 1);
        if (!selected.length && options.minimum) selected = [options.fallback];
        checks.forEach(function (check) {
          check.checked = check.value === options.none ? !selected.length : selected.indexOf(check.value) >= 0;
        });
        var label = selected.length ? selected.map(function (key) { return options.labels[key]; }).join('、') : options.emptyLabel;
        summary.textContent = label;
        trigger.title = label;
        count.hidden = selected.length < 2;
        count.textContent = selected.length > 1 ? String(selected.length) : '';
        count.setAttribute('aria-label', '已选 ' + selected.length + ' 项');
      }

      checks.forEach(function (check) {
        check.addEventListener('change', function () {
          var next = selected.slice();
          if (check.value === options.none) {
            if (check.checked) next = [];
          } else if (check.checked) {
            // 单选时后点的直接顶掉前一个，等于把勾选当单选按钮用。
            if (options.single) next = [check.value];
            else if (next.indexOf(check.value) < 0) next.push(check.value);
          } else {
            next = next.filter(function (value) { return value !== check.value; });
            if (options.minimum && !next.length) {
              check.checked = true;
              toast('至少留一个平台');
              return;
            }
          }
          set(next);
          if (options.onChange) options.onChange(selected.slice());
        });
      });
      trigger.addEventListener('click', function () { setOpen(menu.hidden); });
      root.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && !menu.hidden) {
          event.preventDefault();
          setOpen(false);
          trigger.focus();
          return;
        }
        var navigation = ['ArrowDown', 'ArrowUp', 'Home', 'End'];
        if (navigation.indexOf(event.key) < 0) return;
        if (event.target === trigger) {
          event.preventDefault();
          setOpen(true, event.key === 'ArrowUp' || event.key === 'End' ? checks.length - 1 : 0);
        } else if (checks.indexOf(event.target) >= 0) {
          event.preventDefault();
          var index = checks.indexOf(event.target);
          if (event.key === 'Home') index = 0;
          else if (event.key === 'End') index = checks.length - 1;
          else index = (index + (event.key === 'ArrowDown' ? 1 : -1) + checks.length) % checks.length;
          checks[index].focus();
        }
      });
      root.addEventListener('focusout', function (event) {
        // 点选项文字时，焦点会先短暂回到 body，再由 label 激活复选框。
        // 只在焦点明确移到控件外时收起；点外部的空白由 click 处理。
        if (event.relatedTarget && !root.contains(event.relatedTarget)) setOpen(false);
      });
      document.addEventListener('click', function (event) { if (!root.contains(event.target)) setOpen(false); });
      api = { get: function () { return selected.slice(); }, set: set, close: function () { setOpen(false); } };
      deliverSelects.push(api);
      set(options.initial || []);
      return api;
    }

    // 平台与发送类型：多选结果通过配置保存，菜单外只显示单行摘要。
    var PLATFORM_LABELS = {
      boss: 'BOSS直聘', zhilian: '智联招聘', liepin: '猎聘', qiancheng: '前程无忧'
    };
    var platformSelect = createDeliverMultiSelect('deliverPlatformPicker', {
      labels: PLATFORM_LABELS, minimum: 1, fallback: 'boss', initial: ['boss'], single: true,
      onChange: markDirty
    });
    function selectedPlatforms() { return platformSelect ? platformSelect.get() : ['boss']; }
    function setPlatforms(list) { if (platformSelect) platformSelect.set(list); }

    var sendSelectionTouched = false;
    var legacySendLoaded = false;
    var sendSelect = createDeliverMultiSelect('deliverSendPicker', {
      labels: { PERFECT: '完美符合', COMPREHENSIVE: '综合符合' },
      none: 'NONE', emptyLabel: '暂不自动发送', initial: [],
      onChange: function () { sendSelectionTouched = true; markDirty(); }
    });
    function selectedSendLevels() { return sendSelect ? sendSelect.get() : []; }
    function fillSendLevels(value) {
      if (!sendSelect) return;
      if (Array.isArray(value)) {
        legacySendLoaded = true;
        sendSelect.set(value);
      } else if (!sendSelectionTouched && !legacySendLoaded) {
        legacySendLoaded = true;
        var enabled = false;
        try { enabled = window.localStorage.getItem('rc.deliver.sendMode') === '1'; } catch (error) { /* 默认暂不发送 */ }
        sendSelect.set(enabled ? ['PERFECT'] : []);
      }
    }
    window.deliverSendApi = { selected: selectedSendLevels };

    // 「打开应聘页」的绑定在另一个闭包里，靠这个共享选中的平台。
    window.deliverPlatformApi = {
      selected: selectedPlatforms,
      labels: PLATFORM_LABELS
    };

    function collectDeliverConfig() {
      function value(id) {
        var el = document.getElementById(id);
        return el ? String(el.value || '').trim() : '';
      }
      var platforms = selectedPlatforms();
      return {
        // platform 是兼容字段，永远等于第一个；脚本读 platforms。
        platform: platforms[0] || 'boss',
        platforms: platforms,
        auto_send_levels: selectedSendLevels(),
        city: value('deliverCity'),
        // 薪资改成手填区间；两个都留空交给后端当成「不限」。
        salary_min_k: value('deliverSalaryMin'),
        salary_max_k: value('deliverSalaryMax'),
        // 浮动：在期望区间上下各放宽多少 K，用来多抓一点。
        salary_tolerance: value('deliverSalaryTolerance'),
        // 历史综合搜索字段保持清空；执行端按已确认搜索词依次搜索。
        combined_query: '',
        degree: value('deliverDegree'),
        work_schedule_preference: value('deliverWorkSchedulePreference'),
        // 唯一每次目标：按发送类型累计，各方向共用。
        batch_limit: deliverTargetCount(value('deliverLimit')),
        directions: directionEditor.get(),
        search_terms: searchTermEditor.get(),
        keywords: keywordEditor.get()
      };
    }

    function fillDeliverForm(config) {
      if (!config) return;
      function set(id, next) {
        var el = document.getElementById(id);
        if (el && next !== undefined && next !== null) el.value = String(next);
      }
      setPlatforms(config.platforms && config.platforms.length ? config.platforms : [config.platform]);
      fillSendLevels(config.auto_send_levels);
      set('deliverCity', config.city);
      // null 表示不限，要真的清空输入框，不能沿用 set 的「跳过空值」。
      var minEl = document.getElementById('deliverSalaryMin');
      var maxEl = document.getElementById('deliverSalaryMax');
      if (minEl) minEl.value = config.salary_min_k == null ? '' : String(config.salary_min_k);
      if (maxEl) maxEl.value = config.salary_max_k == null ? '' : String(config.salary_max_k);
      set('deliverSalaryTolerance', config.salary_tolerance);
      set('deliverDegree', config.degree);
      set('deliverWorkSchedulePreference', config.work_schedule_preference == null ? '' : config.work_schedule_preference);
      set('deliverLimit', config.batch_limit);
      refreshSalaryRange();
      if (Array.isArray(config.directions)) directionEditor.set(config.directions);
      if (Array.isArray(config.search_terms)) searchTermEditor.set(config.search_terms);
      else if (Array.isArray(config.directions)) searchTermEditor.set(config.directions);
      if (Array.isArray(config.keywords)) keywordEditor.set(config.keywords);
    }

    // 手填区间 → 顺带算出会用哪几个 BOSS 档位去搜，免得用户以为搜的就是精确区间。
    var SALARY_BANDS = [['402', 0, 3], ['403', 3, 5], ['404', 5, 10],
                        ['405', 10, 20], ['406', 20, 50], ['407', 50, null]];

    function refreshSalaryRange() {
      var minEl = document.getElementById('deliverSalaryMin');
      var maxEl = document.getElementById('deliverSalaryMax');
      var tolEl = document.getElementById('deliverSalaryTolerance');
      var rangeLabel = document.getElementById('deliverSalaryRange');
      if (!minEl || !maxEl || !rangeLabel) return;

      var minText = String(minEl.value || '').trim();
      var maxText = String(maxEl.value || '').trim();
      if (!minText && !maxText) {
        rangeLabel.textContent = '不限';
        rangeLabel.title = '不按薪资筛，交给 AI 按简历里的期望判断';
        return;
      }

      var low = minText === '' ? 0 : Number(minText);
      var high = maxText === '' ? null : Number(maxText);
      if (!isFinite(low) || (high !== null && !isFinite(high))) {
        rangeLabel.textContent = '';
        return;
      }
      if (high !== null && low > high) {
        var swap = low; low = high; high = swap;
      }

      // 浮动：期望区间上下各放宽这么多 K，用来多抓一点。0 就是不放宽。
      var tolerance = Math.max(0, Math.min(50, Number(tolEl && tolEl.value) || 0));
      var accLow = Math.max(0, low - tolerance);
      var accHigh = high === null ? null : high + tolerance;

      // 档位按「含浮动」的区间挑，否则放宽进来的岗位根本搜不到。
      var codes = [];
      SALARY_BANDS.forEach(function (band) {
        if (accLow === 0 || (band[2] !== null && band[2] < accLow)) return;
        codes.push(band[0]);
      });

      var picked = SALARY_BANDS.filter(function (band) { return codes.indexOf(band[0]) >= 0; });
      var actual = '';
      if (picked.length) {
        var bandLow = picked[0][1];
        var bandHigh = picked[picked.length - 1][2];
        actual = bandHigh === null ? bandLow + 'K+' : bandLow + '-' + bandHigh + 'K';
      }

      var expectText = high === null ? low + 'K 起' : low + '-' + high + 'K';
      var acceptText = accHigh === null ? accLow + 'K 起' : accLow + '-' + accHigh + 'K';

      // 有浮动时，「放宽到哪」才是最要紧的信息；没浮动就只在档位和填的不一致时提一句。
      if (tolerance > 0) {
        rangeLabel.textContent = '可接受 ' + acceptText;
      } else if (actual && actual !== expectText) {
        rangeLabel.textContent = '可接受 ' + acceptText;
      } else {
        rangeLabel.textContent = '';
      }
      rangeLabel.title = '期望 ' + expectText + (tolerance > 0 ? '，可接受 ' + acceptText : '');
      if (codes.length) {
        rangeLabel.title += '；BOSS 只支持固定档位，实际按 ' + actual + ' 搜（档位 ' + codes.join('、') + '）';
      }
    }

    function setSaveState(state) {
      if (!deliverSaveBtn) return;
      clearTimeout(deliverSaveBtn._timer);
      if (state === 'saving') {
        deliverSaveBtn.textContent = '保存中…';
        deliverSaveBtn.disabled = true;
        return;
      }
      deliverSaveBtn.disabled = false;
      deliverSaveBtn.textContent = state === 'saved' ? '已保存' : '保存失败';
      deliverSaveBtn._timer = setTimeout(function () {
        deliverSaveBtn.textContent = '确认并保存找岗配置';
      }, 2400);
    }

    function saveDeliverConfig() {
      if (resumeAwaitingUpload || resumeUploading || manualSaveRequest || (analysisId && !activeAnalysis) || analysisInProgress()) {
        if (deliverHint && !manualSaveRequest) deliverHint.textContent = analysisStartReason();
        return;
      }
      var confirmId = analysisPending() ? analysisId : '';
      var config = collectDeliverConfig();
      var payload = Object.assign({}, config);
      if (confirmId) payload.review_id = activeAnalysis.review_id || '';
      if (confirmId && activeAnalysis.status === 'review_ready') {
        payload.selected_directions = Array.from(reviewOptions.querySelectorAll('input:checked'), function (el) { return el.value; });
      }
      var path = confirmId ? analysisUrl(confirmId) + '/confirm' : '/api/deliver/config';
      // 手动点了就不要再让自动保存补一脚，否则同一份配置会写两次。
      clearTimeout(autoSaveTimer);
      setSaveState('saving');
      if (confirmId && resumeButton) resumeButton.disabled = true;
      if (confirmId) lockReviewForm(true);
      manualSaveRequest = Promise.resolve(autoSaveRequest).then(function () {
        return post(path, payload, !!confirmId);
      }).then(function (data) {
        var editedDuringSave = JSON.stringify(collectDeliverConfig()) !== JSON.stringify(config);
        dirty = editedDuringSave;
        if (confirmId && data && data.analysis) {
          showAnalysis(data.analysis);
          if (data.analysis.direction_review) return;
        }
        if (!editedDuringSave && data && data.config) fillDeliverForm(data.config);
        savedOnce = true;
        setSaveState('saved');
        syncState();
        if (deliverHint) {
          deliverHint.textContent = dirty
            ? '已保存提交时的方向；保存期间的新改动仍保留在表单里。'
            : '配置已保存，脚本下次运行就用这份。';
        }
      }).catch(function (error) {
        setSaveState('failed');
        if (deliverStateDot) {
          deliverStateDot.classList.remove('dirty', 'saved');
          deliverStateDot.classList.add('failed');
        }
        var reason = error && error.message ? error.message : String(error);
        if (deliverHint) deliverHint.textContent = '保存失败：' + reason + '（服务没开？）';
      }).finally(function () {
        manualSaveRequest = null;
        if (confirmId) lockReviewForm(reviewInProgress());
        if (confirmId && resumeButton) resumeButton.disabled = false;
      });
      return manualSaveRequest;
    }

    // 待确认时恢复本轮 AI 草稿，其他时候恢复上次保存的配置。
    function restoreAiSuggestions() {
      if (resumeAwaitingUpload || resumeUploading) return;
      if (activeAnalysis && activeAnalysis.direction_review) {
        fillDeliverForm(activeAnalysis.direction_review.draft);
        showReviewOptions(activeAnalysis.direction_review.suggestions);
        syncState();
        return;
      }
      if (activeAnalysis && activeAnalysis.status === 'ready') {
        showAnalysisDraft(activeAnalysis.result);
        return;
      }
      var id = analysisId;
      return api('/api/deliver/config').then(function (data) {
        if (resumeAwaitingUpload || resumeUploading || analysisId !== id) return;
        if (activeAnalysis && activeAnalysis.status === 'ready') {
          showAnalysisDraft(activeAnalysis.result);
          return;
        }
        if (!data || !data.config) return;
        fillDeliverForm(data.config);
        if (activeAnalysis && activeAnalysis.status === 'confirmed') fillConfirmedDirections(activeAnalysis.config);
        dirty = false;
        savedOnce = true;
        syncState();
        if (deliverHint) deliverHint.textContent = '已恢复上次保存的方向、搜索词和关键词。';
      }).catch(function () {
        if (deliverHint) deliverHint.textContent = '读不到服务，没法恢复。';
      });
    }

    function loadDeliverConfig() {
      return api('/api/deliver/config').then(function (data) {
        if (!data || !data.config || dirty || resumeAwaitingUpload || resumeUploading || analysisId) return data;
        fillDeliverForm(data.config);
        savedOnce = true;
        syncState();
        if (deliverHint) deliverHint.textContent = '已载入上次保存的配置；改动会自动保存。';
        return data;
      }).catch(function () {
        if (deliverHint) deliverHint.textContent = '读不到投递配置（服务没开？），当前是默认值，改了也存不下。';
      });
    }

    function analysisUrl(id) {
      return ANALYSIS_PATH + '/' + encodeURIComponent(id);
    }

    function rememberAnalysis(id) {
      analysisId = id;
      try {
        if (id) window.sessionStorage.setItem(ANALYSIS_KEY, id);
        else window.sessionStorage.removeItem(ANALYSIS_KEY);
      } catch (error) {
        // 禁止存储时仍能在当前页面查看任务。
      }
    }

    function setAnalysisStatus(message) {
      if (!analysisStatus) return;
      analysisStatus.hidden = false;
      analysisStatus.textContent = message;
    }

    function showAnalysisDraft(result) {
      directionEditor.set(result.directions);
      searchTermEditor.set(result.search_terms);
      keywordEditor.set(result.keywords);
      setFolded(false);
      markDirty();
      if (deliverHint) deliverHint.textContent = 'AI 建议已填入，检查后点「确认并保存找岗配置」。';
      setAnalysisStatus('V3 分析完成 · 等你确认方向、搜索词和关键词');
    }

    function fillConfirmedDirections(config) {
      if (!config) return;
      directionEditor.set(config.directions);
      if (Array.isArray(config.search_terms)) searchTermEditor.set(config.search_terms);
      else searchTermEditor.set(config.directions);
      keywordEditor.set(config.keywords);
    }

    function lockReviewForm(locked) {
      document.getElementById('deliverKeywordBody').inert = locked;
      deliverRestoreBtn.disabled = locked;
      deliverClearDirectionsBtn.disabled = locked;
    }

    function showReviewOptions(suggestions) {
      reviewOptions.replaceChildren();
      reviewPanel.hidden = !suggestions.length;
      suggestions.forEach(function (item) {
        var row = document.createElement('p');
        var label = document.createElement('label');
        var check = document.createElement('input');
        check.type = 'checkbox';
        check.value = item.direction;
        check.checked = true;
        label.append(check, ' ' + item.direction + ' · ' + item.search_terms.join('、'));
        var reason = document.createElement('div');
        reason.className = 'chip-group-note';
        reason.textContent = item.reason;
        row.append(label, reason);
        reviewOptions.appendChild(row);
      });
    }

    function showAnalysis(analysis) {
      if (!analysis || analysis.analysis_id !== analysisId || resumeAwaitingUpload) return;
      clearTimeout(analysisTimer);
      var previous = activeAnalysis;
      activeAnalysis = analysis;
      resumeName.textContent = analysis.filename;
      resumeName.classList.add('ok');
      lockReviewForm(reviewInProgress());
      if (analysis.status !== 'review_ready') showReviewOptions([]);
      if (analysis.direction_review) {
        var review = analysis.direction_review;
        if (!previous || previous.review_id !== analysis.review_id) fillDeliverForm(review.draft);
        clearTimeout(deliverSaveBtn._timer);
        deliverSaveBtn.disabled = reviewInProgress();
        if (reviewInProgress()) {
          deliverSaveBtn.textContent = '等待方向复核';
          setAnalysisStatus('已保存技能「' + review.added.join('、') + '」，等待 Agent 复核可补充的方向。');
          analysisTimer = setTimeout(function () { refreshAnalysis(analysis.analysis_id); }, 2000);
        } else if (analysis.status === 'review_ready') {
          setFolded(false);
          showReviewOptions(review.suggestions);
          deliverSaveBtn.textContent = '确认并保存找岗配置';
          setAnalysisStatus('新增技能可补充 ' + review.suggestions.length + ' 个方向，选择后请再次保存。');
        } else {
          deliverSaveBtn.textContent = '重新保存并复核';
          setAnalysisStatus('方向复核失败：' + analysis.error);
        }
        if (deliverHint) deliverHint.textContent = analysisStartReason();
      } else if (analysis.status === 'pending' || analysis.status === 'processing') {
        setAnalysisStatus(analysis.status === 'pending' ? '已创建任务 · 等待外部 Agent 通过 MCP 领取' : '外部 Agent 正在按 V3 分析简历');
        analysisTimer = setTimeout(function () { refreshAnalysis(analysis.analysis_id); }, 2000);
      } else if (analysis.status === 'ready') {
        if (deliverSaveBtn) deliverSaveBtn.textContent = '确认并保存找岗配置';
        var config = collectDeliverConfig();
        if (dirty && (config.directions.length || config.keywords.length)) {
          setAnalysisStatus('V3 分析完成 · 保留了当前改动，点「恢复 AI 建议」可查看建议');
        } else {
          showAnalysisDraft(analysis.result);
        }
      } else if (analysis.status === 'confirmed') {
        if (!dirty) fillConfirmedDirections(analysis.config);
        var autoConfirmed = previous && ['review_pending', 'review_processing'].includes(previous.status);
        var message = autoConfirmed ? '新增技能已保存，沿用原方向，可以开始抓取。' : '已确认 · 方向、搜索词和关键词已保存';
        if (autoConfirmed) {
          savedOnce = true;
          setSaveState('saved');
          if (deliverHint) deliverHint.textContent = message;
        }
        setAnalysisStatus(message);
      } else if (analysis.status === 'failed') {
        setAnalysisStatus('分析失败：' + (analysis.error || '请重新发起分析'));
      }
      analyzeButton.disabled = !resumeFile.files.length || analysis.status !== 'failed';
      syncState();
    }

    function refreshAnalysis(id) {
      return request(analysisUrl(id), null, true).then(function (data) {
        if (analysisId === id) showAnalysis(data.analysis);
      }).catch(function (error) {
        if (analysisId !== id || resumeAwaitingUpload) return;
        if (error.status === 404) {
          rememberAnalysis('');
          activeAnalysis = null;
          setAnalysisStatus('这次分析任务已找不到，请选择简历重新分析。');
          syncState();
          return;
        }
        setAnalysisStatus('暂时读不到分析进度，正在重试。');
        analysisTimer = setTimeout(function () { refreshAnalysis(id); }, 5000);
      });
    }

    function startResumeAnalysis() {
      var maxFileMB = 10;
      var file = resumeFile.files[0];
      if (!file || resumeUploading) return;
      if (!/\.(pdf|docx|txt)$/i.test(file.name) || !file.size || file.size > maxFileMB * 1024 * 1024) {
        setAnalysisStatus('请选择 ' + maxFileMB + ' MB 以内、有文本内容的 PDF、DOCX 或 TXT 简历。');
        return;
      }
      var config;
      var emptyDirections = { directions: [], search_terms: [], keywords: [], combined_query: '' };
      var reader = new FileReader();
      resumeUploading = true;
      clearTimeout(autoSaveTimer);
      analyzeButton.disabled = true;
      resumeButton.disabled = true;
      setAnalysisStatus('正在创建 V3 简历分析任务…');
      // 先等旧配置写完，再让后端清掉上一份简历的方向。
      return Promise.all([autoSaveRequest, manualSaveRequest]).then(function () {
        return new Promise(function (resolve, reject) {
          reader.onload = function () { resolve(String(reader.result).split(',', 2)[1]); };
          reader.onerror = function () { reject(new Error('简历文件读取失败')); };
          reader.readAsDataURL(file);
        });
      }).then(function (content) {
        config = Object.assign(collectDeliverConfig(), emptyDirections);
        return post(ANALYSIS_PATH, { filename: file.name, content_base64: content, config: config }, true);
      }).then(function (data) {
        if (!data || !data.analysis || !data.analysis.analysis_id) throw new Error('没有收到分析任务编号');
        resumeAwaitingUpload = false;
        resumeFile.value = '';
        activeAnalysis = null;
        rememberAnalysis(data.analysis.analysis_id);
        fillConfirmedDirections(emptyDirections);
        dirty = JSON.stringify(collectDeliverConfig()) !== JSON.stringify(config);
        savedOnce = true;
        showAnalysis(data.analysis);
        document.dispatchEvent(new Event('console:deliverresumechange'));
        if (deliverHint) deliverHint.textContent = '已开始分析新简历。等新建议返回后，再确认方向、搜索词和关键词。';
      }).catch(function (error) {
        setAnalysisStatus('分析任务创建失败：' + error.message);
        analyzeButton.disabled = false;
      }).finally(function () {
        resumeUploading = false;
        resumeButton.disabled = false;
      });
    }

    function wireResumeAnalysis() {
      if (!resumeButton || !resumeFile || !resumeName || !analyzeButton) return;
      resumeButton.addEventListener('click', function () { resumeFile.click(); });
      resumeFile.addEventListener('change', function () {
        var file = resumeFile.files[0];
        if (!file) return;
        clearTimeout(analysisTimer);
        clearTimeout(autoSaveTimer);
        resumeAwaitingUpload = true;
        lockReviewForm(false);
        showReviewOptions([]);
        deliverSaveBtn.disabled = false;
        if (deliverSaveBtn && !deliverSaveBtn.disabled) deliverSaveBtn.textContent = '确认并保存找岗配置';
        resumeName.textContent = file.name + ' · ' + Math.max(1, Math.round(file.size / 1024)) + ' KB';
        resumeName.classList.add('ok');
        setAnalysisStatus('已选择简历，点「开始 AI 分析」。');
        analyzeButton.disabled = false;
        syncState();
      });
      analyzeButton.addEventListener('click', startResumeAnalysis);
    }

    function restoreResumeAnalysis(data) {
      if (!analyzeButton || !resumeFile || resumeFile.files.length || analysisId) return;
      var id = '';
      if (data && typeof data.analysis_id === 'string') id = data.analysis_id;
      else {
        try { id = window.sessionStorage.getItem(ANALYSIS_KEY) || ''; } catch (error) { /* 忽略存储限制 */ }
      }
      if (id) {
        rememberAnalysis(id);
        refreshAnalysis(id);
      }
    }

    var folded = false;
    try { folded = window.localStorage.getItem(KW_FOLD_KEY) === '1'; } catch (error) { folded = false; }
    setFolded(folded);

    if (keywordToggle) {
      keywordToggle.addEventListener('click', function () {
        setFolded(!keywordPanel.classList.contains('collapsed'));
      });
    }

    if (deliverSaveBtn) deliverSaveBtn.addEventListener('click', saveDeliverConfig);
    if (deliverRestoreBtn) deliverRestoreBtn.addEventListener('click', restoreAiSuggestions);
    if (deliverClearDirectionsBtn) deliverClearDirectionsBtn.addEventListener('click', function () {
      if (resumeUploading || manualSaveRequest) return;
      reviewOptions.querySelectorAll('input:checked').forEach(function (el) { el.checked = false; });
      fillConfirmedDirections({ directions: [], search_terms: [], keywords: [], combined_query: '' });
      ['deliverDirectionInput', 'deliverSearchTermInput', 'deliverKeywordInput'].forEach(function (id) {
        var input = document.getElementById(id);
        if (input) input.value = '';
      });
      markDirty();
    });

    // 改条件也算未保存：不然改了城市以为已经生效，跑起来还是老参数。
    ['deliverCity', 'deliverSalaryMin', 'deliverSalaryMax',
      'deliverSalaryTolerance', 'deliverDegree', 'deliverLimit', 'deliverWorkSchedulePreference'].forEach(function (id) {
      var el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('input', function () { refreshSalaryRange(); markDirty(); });
      el.addEventListener('change', function () { refreshSalaryRange(); markDirty(); });
    });
    refreshSalaryRange();

    // 调试用：参数和关键词都能从内存直接取。
    window.getDeliverConfig = collectDeliverConfig;
    window.getDeliverKeywords = function () { return keywordEditor.get(); };
    // 岗位列表那段脚本在另一个作用域里，开始前要靠这个把没落盘的改动冲掉。
    window.deliverDraft = {
      confirmedId: function () { return analysisStartReason() ? '' : analysisId; },
      startReason: analysisStartReason,
      dirty: function () { return dirty; },
      flush: autoSaveNow
    };

    wireResumeAnalysis();
    loadDeliverConfig().then(restoreResumeAnalysis);

    var restoreButton = document.getElementById('wechatRestoreBtn');
    if (restoreButton) restoreButton.addEventListener('click', restoreWechatRows);
    var pathInput = document.getElementById('wechatPath');
    if (pathInput) {
      pathInput.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') { event.preventDefault(); matchWechat(); }
      });
      wireWechatDrop(pathInput);
    }

    Array.prototype.slice.call(document.querySelectorAll('input[name="pickMode"]'))
      .forEach(function (radio) { radio.addEventListener('change', updateWechatHint); });

    var fixedInput = document.getElementById('fixedIndex');
    if (fixedInput) fixedInput.addEventListener('input', updateWechatHint);

    // 首次进页面先填一次；之后每次切回这一页再读，避免别处改过看不到。
    loadWechat();
    document.addEventListener('console:pagechange', function (event) {
      if (event.detail === 'wechat') loadWechat(true);
    });
  }

  RC.setConnection(false, '本地脚本：连接中…');
  // 前端脚本自身出错时也要留痕：否则页面只会停在「连接中」，看不出为什么。
  window.addEventListener('error', function (event) {
    log('error', '页面脚本出错：' + (event.message || event.error || '未知错误'));
  });
  injectBossLink();
  document.addEventListener('console:pagechange', syncBossLink);
  guardStartClick();
  keepStartClickable();
  watchModeSwitch();
  wireSaveConfig();
  wireShutdown();
  wireWechat();
  applyModeVisibility();

  /* ---------- 岗位列表（简历投递页） ---------- */
  (function wireDeliverJobs() {
    var LEVEL_TEXT = { PERFECT: '完美符合', COMPREHENSIVE: '综合符合', UNCERTAIN: '待确定', UNFIT: '不符合' };
    var STATUS_TEXT = { new: '未正式投递', queued: '待正式投递', applied: '已正式投递', skipped: '已跳过' };
    var CONTACT_TEXT = {
      not_contacted: '未沟通', pending: '待沟通', unverified: '沟通待核实',
      contacted: '已沟通', unknown: '未记录'
    };
    var jobs = [];
    var expandedJobIds = new Set();
    var openJds = new Set();
    var busyJobs = new Set();
    var statusWrites = 0;
    var jobsRevision = 0;
    var hiddenJobSnapshots = new Set();
    var clearJobsBtn = document.getElementById('deliverClearJobsBtn');

    function escapeText(value) {
      return String(value == null ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function levelOf(job) { return LEVEL_TEXT[job.match_level] ? job.match_level : 'NONE'; }

    function jobSnapshotKey(job) {
      // 沟通和投递状态更新也会改变 updated_at，只有重新抓取或评估才重新显示这一条。
      return JSON.stringify([String(job.job_id), job.resume_analysis_id || '', job.scraped_at || '']);
    }

    function hiddenFromCurrentList(job) {
      return hiddenJobSnapshots.has(jobSnapshotKey(job));
    }

    function contactOf(job) {
      if (Object.prototype.hasOwnProperty.call(CONTACT_TEXT, job.contact_status)) return job.contact_status;
      return job.status === 'applied' ? 'unknown' : 'not_contacted';
    }

    function workHoursOf(job) {
      var reported = typeof job.work_hours === 'string' ? job.work_hours.trim() : '';
      if (reported) return reported;

      // 旧岗位没有结构化工时，从 JD 中找明确的工时说明或单列的休息安排。
      var jd = typeof job.jd_text === 'string' ? job.jd_text : '';
      var labeled = jd.match(/(?:^|[\r\n；;])[ \t]*(?:\d+[.、)）][ \t]*)?[【\[]?(?:工作时间|上班时间|工作时段|排班时间|班次)[】\]]?(?:[ \t]*[：:]\s*|[ \t]*\r?\n\s*|[ \t]+)([^\r\n；;]+)/);
      var schedule = labeled ? labeled[1].trim() : '';
      if (/(?:\d{1,2}\s*(?:[:：]\d{2}|点|时|[-–—~～至到]\s*\d{1,2})|(?:早|晚|朝)[一二三四五六七八九十\d]|周[一二三四五六日天末]|[单双]休|大小周|做[五六]休[一二]|月休|轮休|排班|倒班|[白夜早晚]班)/.test(schedule)) {
        var continuation = jd.slice(labeled.index + labeled[0].length).split(/\r?\n/, 2).join(' ');
        var attendance = continuation.match(/(?:每月|月)[ \t]*固定[ \t]*出勤[ \t]*\d{1,2}[ \t]*天/);
        if (attendance && !schedule.includes(attendance[0])) return schedule + ' · ' + attendance[0];
        return schedule;
      }

      var rest = jd.match(/(?:^|[\r\n；;])[ \t]*(周末双休|双休|单双休|单休|大小周|做五休二|做六休一)(?:[！! \t]*(?:周末双休|双休))*[！! \t]*(?=$|[\r\n；;])/);
      return rest ? rest[1] : '工作时间未注明';
    }

    function paint() {
      var body = document.getElementById('deliverBody');
      if (!body) return;
      body.querySelectorAll('details[data-jd]').forEach(function (openJd) {
        if (openJd.open) openJds.add(openJd.dataset.jd);
        else openJds.delete(openJd.dataset.jd);
      });
      var active = document.activeElement;
      var focusedButton = active && active.dataset && body.contains(active) && active.dataset.jobAction
        ? active.dataset : null;
      var levelEl = document.getElementById('deliverLevelFilter');
      var statusEl = document.getElementById('deliverStatusFilter');
      var contactEl = document.getElementById('deliverContactFilter');
      var level = levelEl ? levelEl.value : '';
      var status = statusEl ? statusEl.value : '';
      var contact = contactEl ? contactEl.value : '';

      var visibleJobs = jobs.filter(function (job) {
        return !hiddenFromCurrentList(job);
      });
      if (clearJobsBtn) clearJobsBtn.disabled = !visibleJobs.length;

      var rows = visibleJobs.filter(function (job) {
        if (level && levelOf(job) !== level) return false;
        if (status && (job.status || 'new') !== status) return false;
        if (contact && contactOf(job) !== contact) return false;
        return true;
      });

      var count = document.getElementById('deliverCount');
      if (count) count.textContent = '共 ' + rows.length + ' 个岗位';
      var hint = document.getElementById('deliverFilterHint');
      if (hint) hint.textContent = '';

      if (!rows.length) {
        body.innerHTML = '<tr><td colspan="7"><div class="empty-state">' +
          (visibleJobs.length ? '这个筛选下没有岗位。' :
            jobs.length ? '当前列表已收起。新抓取的岗位会显示在这里，刷新页面可恢复已收起的岗位。'
              : '还没有抓到岗位。<br>点上面的「开始抓取」，每判完一个就会出现在这里，按「完美符合 / 综合符合 / 待确定 / 不符合」分档。') +
          '</div></td></tr>';
        return;
      }

      body.innerHTML = rows.map(function (job) {
        var levelKey = levelOf(job);
        var levelLabel = LEVEL_TEXT[levelKey] || '未判断';
        var statusKey = Object.prototype.hasOwnProperty.call(STATUS_TEXT, job.status) ? job.status : 'new';
        var applicationUnverified = statusKey === 'applied' && !job.application_confirmed;
        var statusText = applicationUnverified ? '投递记录待核实' : STATUS_TEXT[statusKey];
        var contactKey = contactOf(job);
        var contactNote = [job.contacted_at, job.contact_note].filter(Boolean).join(' · ');
        var expanded = expandedJobIds.has(String(job.job_id));
        var controls = ' aria-expanded="' + expanded + '"' +
          (expanded ? ' aria-controls="' + detailId(job) + '"' : '');
        return '<tr' + (expanded ? ' class="job-row-open"' : '') + '>' +
          '<td><strong class="job-title">' + escapeText(job.title || '未命名岗位') + '</strong>' +
            (job.career_reference ? jobMeta('高参考优先级') : '') + jobMeta(job.location) + jobCaptureMeta(job) + '</td>' +
          '<td>' + escapeText(job.company || '') + jobMeta(workHoursOf(job)) + '</td>' +
          '<td>' + escapeText(job.salary || '') + '</td>' +
          '<td><span class="job-level ' + levelKey + '">' + levelLabel + '</span></td>' +
          '<td><span class="job-status ' + contactKey + '">' + CONTACT_TEXT[contactKey] + '</span>' +
            jobMeta(contactNote) + '</td>' +
          '<td><span class="job-status ' + (applicationUnverified ? 'application-unverified' : statusKey) + '">' + statusText + '</span></td>' +
          '<td><div class="job-row-actions">' +
            jobButton(job, 'toggle', expanded ? '收起详情' : '查看详情', controls, 'row-link') +
            jobButton(job, 'open', '打开原页',
              job.job_url ? '' : ' disabled title="这条岗位没有原页链接"', 'row-link') +
          '</div></td></tr>' + (expanded ? renderDetail(job, levelKey, statusText, contactKey) : '');
      }).join('');

      if (focusedButton) {
        var replacement = Array.from(body.querySelectorAll('[data-job-action]')).find(function (button) {
          return button.dataset.jobId === focusedButton.jobId && button.dataset.jobAction === focusedButton.jobAction;
        });
        if (replacement) replacement.focus({ preventScroll: true });
      }
    }

    function detailId(job) { return 'deliver-detail-' + encodeURIComponent(job.job_id); }

    function jobButton(job, action, label, attrs, className) {
      var busy = action !== 'toggle' && busyJobs.has(String(job.job_id));
      return '<button type="button"' + (className ? ' class="' + className + '"' : '') +
        ' data-job-action="' + action + '" data-job-id="' + escapeText(job.job_id) + '"' +
        (busy && !attrs.includes(' disabled') ? ' disabled' : '') + attrs + '>' + label + '</button>';
    }

    function renderDetail(job, levelKey, statusText, contactKey) {
      var score = Number.isFinite(job.match_score) ? ' · ' + job.match_score + ' 分' : '';
      var company = job.company_info || {};
      var meta = [job.experience, job.degree, company.industry, company.scale, company.stage,
        job.is_major_company === true ? '大厂' : ''].filter(Boolean).join(' · ');
      var tags = Array.isArray(job.tags) ? job.tags.join(' · ') : '';
      var progress = [CONTACT_TEXT[contactKey], statusText, job.contacted_at, job.contact_note,
        job.first_contact_requires_review ? '首次沟通需人工核实' : '',
        job.application_confirmed && job.status === 'applied' && job.applied_at ? '正式投递于 ' + job.applied_at : '',
        job.updated_at ? '更新于 ' + job.updated_at : ''].filter(Boolean).join(' · ');
      var sections = typeof window.renderJobDetailSections === 'function'
        ? window.renderJobDetailSections(job, openJds.has(String(job.job_id))) : '';
      return '<tr class="job-detail-row"><td colspan="7"><article class="job-detail" id="' + detailId(job) +
        '" aria-label="岗位详情"><header><h3>' + escapeText(job.title || '未命名岗位') + '</h3>' +
        jobMeta((LEVEL_TEXT[levelKey] || '未判断') + score + (meta ? ' · ' + meta : '')) +
        jobCaptureMeta(job) + jobMeta(tags) + jobMeta(progress) + '</header>' + (sections || '<p class="job-meta">暂无详细判定。</p>') +
        '<div class="job-detail-actions">' +
          jobButton(job, 'queued', '标为待投', '') +
          jobButton(job, 'applied', '标为正式已投', '') +
          jobButton(job, 'skipped', '不投', '') +
        '</div></article></td></tr>';
    }

    function jobMeta(value) {
      if (typeof value !== 'string' || !value.trim()) return '';
      var safe = escapeText(value);
      return '<p class="job-meta" title="' + safe + '">' + safe + '</p>';
    }

    function jobCaptureMeta(job) {
      return typeof window.jobScrapedAtLabel === 'function' ? jobMeta(window.jobScrapedAtLabel(job)) : '';
    }

    function paintStats(stats) {
      if (!stats) {
        var current = jobs.filter(isCurrentAssessment);
        stats = {
          queued: current.filter(function (job) { return job.status === 'queued'; }).length,
          contacted: current.filter(function (job) { return job.contact_status === 'contacted'; }).length,
          formal_applied: current.filter(function (job) {
            return job.status === 'applied' && !!job.application_confirmed;
          }).length
        };
      }
      var queued = document.getElementById('deliverQueued');
      var contacted = document.getElementById('deliverContacted');
      var applied = document.getElementById('deliverApplied');
      if (queued) queued.textContent = String(stats.queued || 0);
      if (contacted) contacted.textContent = String(stats.contacted || 0);
      if (applied) applied.textContent = String(stats.formal_applied || 0);
    }

    var jobsRequest = null;
    var jobsSnapshot = null;

    function load() {
      if (jobsRequest) return jobsRequest;
      if (statusWrites) return;
      var revision = jobsRevision;
      jobsRequest = api('/api/jobs').then(function (data) {
        if (revision !== jobsRevision) return;
        if (!data || !Array.isArray(data.jobs)) throw new Error('岗位数据格式不正确');
        var snapshot = JSON.stringify([data.jobs, data.current_stats]);
        if (snapshot === jobsSnapshot) return;
        jobsSnapshot = snapshot;
        jobs = data.jobs.sort(window.compareJobRecency);
        paintStats(data.current_stats);
        paint();
      }).catch(function () {
        jobsSnapshot = null;
        var hint = document.getElementById('deliverFilterHint');
        if (hint) hint.textContent = '暂时读不到最新岗位，正在重试…';
      }).finally(function () {
        jobsRequest = null;
      });
      return jobsRequest;
    }

    var jobList = document.getElementById('deliverBody');
    if (clearJobsBtn) clearJobsBtn.addEventListener('click', function () {
      jobs.forEach(function (job) {
        hiddenJobSnapshots.add(jobSnapshotKey(job));
      });
      paint();
    });
    if (jobList) jobList.addEventListener('click', function (event) {
      var button = event.target.closest('button[data-job-action]');
      if (!button || !jobList.contains(button)) return;
      var id = button.dataset.jobId;
      var action = button.dataset.jobAction;
      if (action === 'toggle') {
        if (expandedJobIds.has(id)) expandedJobIds.delete(id);
        else expandedJobIds.add(id);
        paint();
        return;
      }
      var job = jobs.find(function (entry) { return String(entry.job_id) === id; });
      if (!job || busyJobs.has(id)) return;
      var updatingStatus = action === 'queued' || action === 'applied' || action === 'skipped';
      if (!updatingStatus && (action !== 'open' || !job.job_url)) return;

      busyJobs.add(id);
      if (updatingStatus) {
        statusWrites += 1;
        jobsRevision += 1;
      }
      paint();
      var result = updatingStatus
        ? post('/api/jobs/' + encodeURIComponent(id) + '/status', { status: action })
        : post('/api/open-job', { url: job.job_url }, true);
      result.then(function (data) {
        if (!data || !data.ok) throw new Error((data && data.error) || '操作失败');
        if (updatingStatus) {
          jobs = jobs.map(function (entry) { return String(entry.job_id) === id ? data.job : entry; });
          jobsSnapshot = null;
        } else {
          toast('已在应聘浏览器打开岗位原页');
        }
      }).catch(function (error) {
        toast(error.message || '操作失败');
      }).finally(function () {
        busyJobs.delete(id);
        if (updatingStatus) statusWrites -= 1;
        paint();
        if (updatingStatus && !statusWrites) Promise.resolve(jobsRequest).then(load);
      });
    });

    var summaryStatus = document.getElementById('deliverSummaryStatus');
    var summaryBody = document.getElementById('deliverSummaryBody');
    var summaryRead = null;
    var summarySnapshot;
    var summaryUnavailable = false;

    function summaryText(value) {
      return typeof value === 'string' ? value.trim() : '';
    }

    function summaryItems(values) {
      return Array.isArray(values) ? values.map(summaryText).filter(Boolean).map(escapeText) : [];
    }

    function summarySection(title, items, heading) {
      heading = heading || 'h3';
      return items.length ? '<section><' + heading + '>' + title + '</' + heading + '><ul class="deliver-summary-list">' + items.map(function (item) {
        return '<li>' + item + '</li>';
      }).join('') + '</ul></section>' : '';
    }

    function targetMode(data) {
      var sending = data.target_mode ? data.target_mode === 'sending' : !!data.send;
      var levels = Array.isArray(data.target_levels) ? data.target_levels : data.auto_send_levels;
      if (!Array.isArray(levels) || !levels.length) levels = sending ? ['PERFECT'] : ['PERFECT', 'COMPREHENSIVE'];
      var names = { PERFECT: '完美符合', COMPREHENSIVE: '综合符合' };
      return {
        sending: sending,
        label: levels.filter(function (level, index, values) {
          return names[level] && values.indexOf(level) === index;
        }).map(function (level) { return names[level]; }).join('＋')
      };
    }

    function summaryCounts(counts, report) {
      counts = counts || {};
      report = report || {};
      var labels = { judged: '已评估', eligible: '可投递', contacted: '首次沟通', target: '目标' };
      var hasProgress = Number.isInteger(counts.target_progress) && counts.target_progress >= 0;
      var mode = targetMode(report);
      if (hasProgress) {
        labels.eligible = '匹配岗位';
        labels.contacted = '已发送';
        labels.target = mode.sending ? '发送目标' : '筛选目标';
      }
      var pieces = Object.keys(labels).filter(function (key) {
        return Number.isInteger(counts[key]) && counts[key] >= 0;
      }).map(function (key) {
        var value = key === 'target' && hasProgress ? counts.target_progress + ' / ' + counts[key] : counts[key];
        return '<div><dt>' + labels[key] + '</dt><dd>' + value + '<small>个</small></dd></div>';
      });
      return pieces.length ? '<dl class="deliver-summary-metrics" aria-label="本轮结果统计">' + pieces.join('') + '</dl>' : '';
    }

    function summaryResults(report) {
      var counts = summaryCounts(report.counts, report);
      if (report.target_mode) {
        var target = targetMode(report);
        counts += '<p class="deliver-summary-note">目标档位 · ' + escapeText(target.label) +
          (report.counts && report.counts.unverified > 0 ? '；待核实 ' + report.counts.unverified + ' 个已占用目标。' : '') + '</p>';
      }
      var levels = report.level_counts || {};
      var names = { PERFECT: '完美符合', COMPREHENSIVE: '综合符合', UNCERTAIN: '待确定', UNFIT: '不符合' };
      var distribution = Object.keys(names).filter(function (level) {
        return Number.isInteger(levels[level]) && levels[level] >= 0;
      }).map(function (level) { return '<span>' + names[level] + '<strong>' + levels[level] + '</strong></span>'; });
      if (distribution.length) counts += '<div class="deliver-summary-distribution" aria-label="匹配档次分布">' + distribution.join('') + '</div>';
      var partial = report.status === 'stopped' ? '本轮已停止' : report.status === 'failed' ? '本轮未完成' : '';
      if (partial && report.summary_status !== 'empty') counts += '<p class="deliver-summary-note">' + partial + '，仅汇总已评估岗位。</p>';
      if (report.recovered && distribution.length) counts += '<p class="deliver-summary-note">匹配分布按本轮保留的判岗记录统计。</p>';
      var error = summaryText(report.error);
      if (error) counts += '<p class="deliver-summary-note">轮次说明 · ' + escapeText(error) + '</p>';
      return counts ? '<div class="deliver-summary-results">' + counts + '</div>' : '';
    }

    function summaryRelatedJobs(value, limit) {
      return Array.isArray(value) ? value.slice(0, limit || 5).filter(Boolean).map(function (job) {
        var title = summaryText(job.title);
        var company = summaryText(job.company);
        var label = [title, company, summaryText(job.salary)].filter(Boolean).join(' · ');
        if (!label) return '';
        var link = escapeText(label);
        try {
          var url = new URL(job.job_url);
          if (url.protocol === 'https:' || url.protocol === 'http:') {
            link = '<a href="' + escapeText(url.href) + '" target="_blank" rel="noopener noreferrer">' + link + '</a>';
          }
        } catch (error) { /* 缺少原页时保留关联岗位名称。 */ }
        return '<li>' + link + '</li>';
      }).filter(Boolean) : [];
    }

    function summaryResumeEdit(item, index, linked) {
        var location = summaryText(item.location);
        var basis = summaryText(item.basis);
        var suggestion = summaryText(item.suggestion);
        var pending = summaryItems(item.pending_checks);
        // 旧数据或手工数据也必须满足证据和待确认条件，才展示可直接补写的文案。
        var draft = basis && Array.isArray(item.pending_checks) && item.pending_checks.length === 0 ? summaryText(item.draft) : '';
        if (!location && !basis && !suggestion && !pending.length && !draft) return '';
        var jobs = summaryRelatedJobs(item.jobs);
        var explanation = !linked || !draft
          ? (basis ? '<p>' + escapeText(basis) + '</p>' : '') + (suggestion ? '<p>' + escapeText(suggestion) + '</p>' : '')
          : '';
        var pendingFacts = pending.length ? '<p>补写前需要确认：</p><ul class="deliver-summary-list">' + pending.map(function (value) {
            return '<li>' + value + '</li>';
          }).join('') + '</ul>' : '';
        var heading = linked ? 'h6' : 'h5';
        return '<div class="deliver-summary-resume-item"><div class="deliver-summary-job-heading"><' + heading + '>' +
          escapeText(location || '补写建议 ' + (index + 1)) + '</' + heading + '></div>' +
          (jobs.length ? '<ul class="deliver-summary-resume-jobs" aria-label="关联岗位">' + jobs.join('') + '</ul>' : '') +
          explanation + pendingFacts +
          (draft ? '<div class="deliver-summary-resume-draft"><div class="deliver-summary-resume-draft-head"><span>可补写文案</span>' +
            '<button type="button" class="mini-btn" data-summary-copy>复制文案</button></div><p data-summary-draft>' +
            escapeText(draft) + '</p></div>' : '') + '</div>';
    }

    function summaryResumeOptimization(summary) {
      var edits = Array.isArray(summary.resume_optimization) ? summary.resume_optimization.slice(0, 3).filter(function (item) {
        return item && typeof item === 'object';
      }).map(function (item, index) {
        var content = summaryResumeEdit(item, index, false);
        return content ? '<li>' + content + '</li>' : '';
      }).filter(Boolean) : [];
      return edits.length ? '<section class="deliver-summary-resume"><h4>简历补写建议</h4><ol class="deliver-summary-stretch">' + edits.join('') + '</ol></section>' : '';
    }

    function summaryResumeReview(summary) {
      var edits = Array.isArray(summary.resume_optimization) ? summary.resume_optimization.slice(0, 3) : [];
      var usedEdits = [];
      var weaknesses = Array.isArray(summary.resume_weaknesses) ? summary.resume_weaknesses.filter(function (item) {
        return item && typeof item === 'object';
      }).map(function (item) {
        var issue = summaryText(item.issue);
        var analysis = [summaryText(item.basis), summaryText(item.impact)].filter(Boolean).join(' ');
        var suggestion = summaryText(item.suggestion);
        if (!issue && !analysis && !suggestion) return '';
        var linked = edits.map(function (edit, index) {
          if (!issue || !edit || usedEdits.indexOf(index) !== -1 || !Array.isArray(edit.related_issues) || edit.related_issues.indexOf(issue) === -1) return '';
          usedEdits.push(index);
          return summaryResumeEdit(edit, index, true);
        }).join('');
        return '<li>' + (issue ? '<div class="deliver-summary-job-heading"><h5>' + escapeText(issue) + '</h5></div>' : '') +
          (analysis ? '<p>' + escapeText(analysis) + '</p>' : '') +
          (suggestion ? '<p>' + escapeText(suggestion) + '</p>' : '') +
          (linked ? '<div class="deliver-summary-linked-edits">' + linked + '</div>' : '') + '</li>';
      }).filter(Boolean) : [];
      var content = summarySection('简历优势', summaryItems(summary.strengths), 'h4') +
        (weaknesses.length ? '<section><h4>简历劣势与改进</h4><ol class="deliver-summary-stretch">' + weaknesses.join('') + '</ol></section>' : '') +
        summaryResumeOptimization({resume_optimization: edits.filter(function (item, index) {
          return usedEdits.indexOf(index) === -1;
        })});
      return content ? '<section class="deliver-summary-resume-review"><h3>简历诊断与修改建议</h3>' + content + '</section>' : '';
    }

    if (summaryBody) summaryBody.addEventListener('click', function (event) {
      var button = event.target.closest('button[data-summary-copy]');
      if (!button || !summaryBody.contains(button)) return;
      var item = button.closest('.deliver-summary-resume-item');
      var draft = item && item.querySelector('[data-summary-draft]');
      if (!draft || !draft.textContent.trim()) return;
      var text = draft.textContent;
      function copyWithSelection() {
        var area = document.createElement('textarea');
        area.value = text;
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        try {
          area.select();
          return document.execCommand('copy');
        } catch (error) {
          return false;
        } finally {
          document.body.removeChild(area);
        }
      }
      button.disabled = true;
      var copy = navigator.clipboard && navigator.clipboard.writeText
        ? navigator.clipboard.writeText(text).then(function () { return true; }, copyWithSelection)
        : Promise.resolve(copyWithSelection());
      copy.then(function (success) {
        if (success) {
          button.textContent = '已复制';
          setTimeout(function () { button.textContent = '复制文案'; }, 2000);
        } else {
          toast('复制失败，请选中文案复制');
        }
      }).finally(function () { button.disabled = false; });
    });

    function summaryRecommendations(summary) {
      var skills = Array.isArray(summary.skills) ? summary.skills.filter(Boolean).map(function (item) {
        var skill = summaryText(item.skill);
        var action = summaryText(item.action);
        if (!skill && !action) return '';
        var jobs = summaryRelatedJobs(item.jobs);
        return '<li class="deliver-summary-learning-item">' +
          (skill ? '<div class="deliver-summary-job-heading"><h4>' + escapeText(skill) + '</h4></div>' : '') +
          (jobs.length ? '<ul class="deliver-summary-resume-jobs" aria-label="关联岗位">' + jobs.join('') + '</ul>' : '') +
          (action ? '<p class="deliver-summary-skill-action">' + escapeText(action) + '</p>' : '') + '</li>';
      }).filter(Boolean) : [];
      var careers = (summary.career_directions || []).map(function (item) {
        var jobs = summaryRelatedJobs(item.jobs, item.jobs.length);
        return '<li><h4>' + escapeText(item.direction) + '</h4><p>' + escapeText(item.next_step) +
          '</p><ul class="deliver-summary-resume-jobs">' + jobs.join('') + '</ul></li>';
      });
      var stretch = Array.isArray(summary.stretch_jobs) ? summary.stretch_jobs.filter(Boolean).map(function (item) {
        var title = summaryText(item.title) || summaryText(item.company);
        var company = summaryText(item.title) ? summaryText(item.company) : '';
        if (!title) return '';
        var heading = escapeText(title);
        try {
          var url = new URL(item.job_url);
          if (url.protocol === 'https:' || url.protocol === 'http:') {
            heading = '<a href="' + escapeText(url.href) + '" target="_blank" rel="noopener noreferrer">' + heading + '</a>';
          }
        } catch (error) { /* 缺少链接时仍显示建议。 */ }
        var reason = summaryText(item.reason);
        var gap = summaryText(item.gap);
        var nextStep = summaryText(item.next_step);
        var fields = (reason ? '<div><dt>推荐理由</dt><dd>' + escapeText(reason) + '</dd></div>' : '') +
          (gap ? '<div><dt>需补强</dt><dd>' + escapeText(gap) + '</dd></div>' : '') +
          (nextStep ? '<div><dt>下一步</dt><dd>' + escapeText(nextStep) + '</dd></div>' : '');
        return '<li><div class="deliver-summary-job-heading"><h4>' + heading + '</h4>' +
          (company ? '<span class="deliver-summary-job-company">' + escapeText(company) + '</span>' : '') + '</div>' +
          (fields ? '<dl class="deliver-summary-job-fields">' + fields + '</dl>' : '') + '</li>';
      }).filter(Boolean) : [];
      return summaryResumeReview(summary) +
        summarySection('本轮卡点', summaryItems(summary.issues)) +
        summarySection('岗位特点', summaryItems(summary.job_patterns)) +
        (careers.length ? '<section><h3>今后可发展的方向</h3><ol class="deliver-summary-stretch">' + careers.join('') + '</ol></section>' : '') +
        (skills.length ? '<section><h3>职业发展与技能建议</h3><ol class="deliver-summary-stretch deliver-summary-learning">' + skills.join('') + '</ol></section>' : '') +
        (stretch.length ? '<section><h3>可冲刺岗位</h3><ol class="deliver-summary-stretch">' + stretch.join('') + '</ol></section>' : '');
    }

    function summaryAnalysis(summary) {
      if (!summary) return '<p class="deliver-summary-note">详细分析待生成。</p>';
      var overview = summaryText(summary.overview);
      var content = (overview ? '<section class="deliver-summary-overview"><h3>本轮概览</h3><p>' + escapeText(overview) + '</p></section>' : '') + summaryRecommendations(summary);
      return content ? '<div class="deliver-summary-analysis">' + content + '</div>' : '<p class="deliver-summary-note">本轮尚未生成具体建议。</p>';
    }

    function previousSummarySection(report) {
      if (!report) return '';
      var title = report.summary_status === 'ready' && report.summary ? '上次投递总结' : '上次评估结果';
      var endedDate = Number.isFinite(report.ended_at) ? new Date(report.ended_at * 1000) : null;
      var date = endedDate && Number.isFinite(endedDate.getTime())
        ? '<time datetime="' + endedDate.toISOString() + '">' + escapeText(endedDate.toLocaleString('zh-CN', { hour12: false })) + '</time>'
        : '<span class="deliver-summary-date">完成时间未记录</span>';
      return '<section class="deliver-summary-previous"><header class="deliver-summary-previous-head"><h3>' + title + '</h3>' + date + '</header>' +
        '<p class="deliver-summary-note">基于当时确认的简历，供回顾参考。</p>' +
        summaryResults(report) + summaryAnalysis(report.summary) + '</section>';
    }

    function paintDeliverySummary(report) {
      if (!summaryStatus || !summaryBody) return;
      var snapshot = JSON.stringify(report);
      if (snapshot === summarySnapshot && !summaryUnavailable) return;
      summarySnapshot = snapshot;
      summaryUnavailable = false;
      if (!report) {
        summaryStatus.textContent = '暂无投递轮次';
        summaryBody.textContent = '完成一轮岗位评估后，可在这里查看结果与建议。';
        return;
      }
      var partial = report.status === 'stopped' ? '本轮已停止' : report.status === 'failed' ? '本轮未完成' : '';
      var previous = report.previous;
      var previousCaption = previous
        ? (previous.summary_status === 'ready' && previous.summary ? '可查看上次总结' : '可查看上次评估结果')
        : '';
      var content;
      if (report.summary_status === 'ready' && report.summary) {
        summaryStatus.textContent = '已生成';
        content = summaryAnalysis(report.summary);
      } else if (report.summary_status === 'running') {
        summaryStatus.textContent = '本轮进行中';
        content = '<p class="deliver-summary-note">本轮结束后生成总结。</p>';
      } else if (report.summary_status === 'awaiting_agent') {
        summaryStatus.textContent = '已统计结果';
        content = '<p class="deliver-summary-note">详细分析待生成。可在已接入 MCP 的会话发送「生成本轮总结」。</p>';
      } else if (report.summary_status === 'no_current_run') {
        summaryStatus.textContent = previousCaption || '当前简历暂无投递轮次';
        content = '<p class="deliver-summary-note">当前简历暂无投递轮次。</p>' + previousSummarySection(previous);
      } else {
        summaryStatus.textContent = [partial || '本轮暂无岗位结果', previousCaption].filter(Boolean).join(' · ');
        content = '<p class="deliver-summary-note">本轮没有保存可总结的岗位评估。</p>' + previousSummarySection(previous);
      }
      summaryBody.innerHTML = summaryResults(report) + content;
    }

    function loadDeliverySummary() {
      if (!summaryStatus || !summaryBody || summaryRead) return;
      var read = request('/api/deliver/summary', null, true).then(function (data) {
        if (summaryRead !== read) return;
        if (!data || !data.ok || !Object.prototype.hasOwnProperty.call(data, 'report')) {
          throw new Error('总结数据格式不正确');
        }
        paintDeliverySummary(data.report);
      }).catch(function (error) {
        if (summaryRead !== read || summaryUnavailable) return;
        summaryUnavailable = true;
        summaryStatus.textContent = '暂时无法更新';
        if (!summarySnapshot || summarySnapshot === 'null') {
          summaryBody.textContent = error.status === 404
            ? '本地服务尚未加载投递总结接口。重启本地服务后会重新读取。'
            : '暂时读不到本轮总结，正在重试。';
        }
      }).finally(function () {
        if (summaryRead === read) summaryRead = null;
      });
      summaryRead = read;
      return read;
    }

    function refreshVisibleDelivery() {
      var page = document.getElementById('page-deliver');
      if (page && page.classList.contains('active') && !document.hidden) {
        load();
        loadDeliverySummary();
      }
    }

    ['deliverContactFilter', 'deliverStatusFilter', 'deliverLevelFilter'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.addEventListener('change', paint);
    });

    document.addEventListener('console:pagechange', function (event) {
      if (event.detail === 'deliver') pollRun();
    });
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) refreshVisibleDelivery();
    });
    document.addEventListener('console:deliverresumechange', function () {
      summaryRead = null;
      paintDeliverySummary(null);
      refreshVisibleDelivery();
    });

    /* ---------- 开始抓取：脚本抓一条、AI 判一条、发或不发 ---------- */
    var startBtn = document.getElementById('deliverStartBtn');
    var stopBtn = document.getElementById('deliverStopBtn');
    var pauseBtn = document.getElementById('deliverPauseBtn');
    // 这里必须自己取一次：上面的 deliverHint 是另一个函数里的局部变量，
    // 在这儿读会抛 ReferenceError，被 pollRun 的 catch 吞掉——
    // 表现就是「进度和错误状态都不更新」，而且要等很久才发现。
    var deliverHint = document.getElementById('deliverHint');
    var agentHint = document.getElementById('deliverAgentHint');
    var runLabel = document.getElementById('deliverStateLabel');
    var runDot = document.getElementById('deliverDot');
    var runTimer = null;
    var runError = '';
    var runRead = null;
    var startingRun = false;
    //: 手动操作（打开应聘页、停止请求）写的提示，先压住轮询 15 秒，
    //: 否则空闲轮询会把上一轮的总结糊上来，用户根本看不到刚做完什么。
    var hintHoldUntil = 0;
    var runningDeliver = false;

    // 配置那边的自动保存：开始前要先把没落盘的改动写进去。
    var draft = window.deliverDraft || {
      confirmedId: function () { return ''; },
      startReason: function () { return '先选择简历，完成 AI 分析并确认方向。'; },
      dirty: function () { return false; },
      flush: function () { return Promise.resolve(true); }
    };

    function isActiveRun(state) {
      if (state.run_id && state.status) return state.status === 'starting' || state.status === 'running';
      return !!state.running;
    }

    function paintRun(state) {
      var running = isActiveRun(state);
      var activityChanged = runningDeliver !== running;
      runningDeliver = running;
      var reviewing = state.mode === 'review';
      var waiting = running && state.agent_status === 'waiting';
      var working = running && state.agent_status === 'working';
      if (runLabel) {
        runLabel.textContent = waiting ? '等待 Agent' : working ? 'Agent 判岗中' :
          running ? (reviewing ? '重读原岗位中' : '抓取中') : state.status === 'finished' ? '本轮已完成' :
          state.status === 'stopped' ? '本轮已停止' : state.status === 'failed' ? '本轮失败' : '待机中';
      }
      if (runDot) {
        runDot.classList.toggle('running', running && !waiting);
        runDot.classList.toggle('paused', waiting);
      }
      if (agentHint) {
        agentHint.hidden = !running || !state.run_id;
        if (!agentHint.hidden) {
          agentHint.textContent = '在已接入 MCP 的固定会话发一次「开始判岗」。轮次编号：' +
            state.run_id + '。';
        }
      }
      var target = targetMode(state);
      var progress = Number.isInteger(state.target_progress) ? state.target_progress
        : target.sending ? (state.sent || 0) + (state.unverified || 0) : state.eligible;
      var targetProgress = Number.isInteger(progress)
        ? (target.sending ? '本轮发送' : '本轮筛选') + '（' + target.label + '）' + progress +
          (state.eligible_target ? ' / ' + state.eligible_target : '') + ' 个，' : '';
      if (startBtn) {
        startBtn.disabled = running || startingRun;
        startBtn.textContent = running ? '运行中…' : '开始抓取';
      }
      if (stopBtn) stopBtn.disabled = !running;
      // 这一版没有暂停：脚本停在等判定，暂停和停止是一回事。
      if (pauseBtn) pauseBtn.disabled = true;
      if (deliverHint && Date.now() >= hintHoldUntil) {
        deliverHint.classList.toggle('error', !running && !!state.error);
        if (running) {
          var title = (state.current && state.current.title) || '';
          var phase = waiting ? '等待 Agent 领取 · ' : working ? 'Agent 正在判岗 · ' : '';
          deliverHint.textContent = phase + (reviewing
            ? '重读岗位原页' + (title ? ' · ' + title : '')
            : targetProgress + '已判定 ' + (state.done || 0) + ' 个，已发送 ' + (state.sent || 0) + ' 个' +
              (state.unverified > 0 ? '，待核实 ' + state.unverified + ' 个' : '') +
              (title ? ' · 当前：' + title + (state.current.waiting ? '（等 AI 判断）' : '') : ''));
        } else if (state && state.error) {
          deliverHint.textContent = targetProgress + state.error;
        } else if (state && state.summary) {
          deliverHint.textContent = state.summary;
        } else if (state.status === 'finished' || state.status === 'stopped') {
          deliverHint.textContent = state.status === 'finished' ? '本轮已完成。' : '本轮已停止。';
        }
      }
      if (!running && state && state.error && state.error !== runError) {
        runError = state.error;
        log('error', (reviewing ? '复评已停止：' : '投递已停止：') + state.error);
      }
      if (activityChanged) paint();
    }

    // 用户刚做完一个动作，提示先停一会儿，别被轮询立刻覆盖。
    function holdHint(message) {
      if (!deliverHint) return;
      deliverHint.textContent = message;
      deliverHint.classList.remove('error');
      hintHoldUntil = Date.now() + 15000;
      // 自动保存在另一个闭包里，用元素上的时间戳告诉它「先别盖」。
      deliverHint._holdUntil = hintHoldUntil;
    }

    function pollRun() {      // 岗位也会被其他页面或 Agent 修改，列表独立于本轮处理计数更新。
      refreshVisibleDelivery();
      if (startingRun || runRead) return runRead;
      var refresh = api('/api/deliver/run').then(function (data) {
        if (runRead !== refresh) return;
        var state = (data && data.state) || {};
        paintRun(state);
        if (isActiveRun(state)) {
          if (!runTimer) runTimer = setInterval(pollRun, 2000);
        } else if (runTimer) {
          clearInterval(runTimer);
          runTimer = null;
        }
      }).catch(function () { /* 状态读不到不打扰 */ }).finally(function () {
        if (runRead === refresh) runRead = null;
      });
      runRead = refresh;
      return refresh;
    }

    function launchDelivery(path, options) {
      if (startingRun || runningDeliver) return;
      var analysisId = draft.confirmedId();
      if (!analysisId) {
        var reason = draft.startReason();
        if (deliverHint) deliverHint.textContent = reason;
        return;
      }
      startingRun = true;
      runRead = null;
      runError = '';
      if (startBtn) {
        startBtn.disabled = true;
        startBtn.textContent = '启动中…';
      }
      paint();
      // 先把还没落盘的改动写下去，不然脚本读到的是上一轮的值。
      var flushed = draft.dirty() ? draft.flush() : Promise.resolve(true);
      return flushed.then(function (ok) {
        if (draft.confirmedId() !== analysisId) throw new Error(draft.startReason() || '确认的简历有变化，请重新开始');
        if (!ok || draft.dirty()) throw new Error('改动还没保存成功，先点「确认并保存找岗配置」再试');
        var payload = Object.assign({ analysis_id: analysisId }, options);
        var levels = window.deliverSendApi ? window.deliverSendApi.selected() : [];
        payload.auto_send_levels = levels;
        payload.send = levels.length > 0;
        return post(path, payload, true);
      }).then(function (data) {
        if (!data || !data.ok) throw new Error((data && data.error) || '没起来');
        startingRun = false;
        if (data.run_id) {
          summaryRead = null;
          paintDeliverySummary({ summary_status: 'running' });
          paintRun({ run_id: data.run_id, status: data.status || 'starting', mode: data.mode, agent_status: 'waiting' });
        }
        if (!runTimer) runTimer = setInterval(pollRun, 2000);
        pollRun();
      }).catch(function (error) {
        startingRun = false;
        if (startBtn) {
          startBtn.disabled = false;
          startBtn.textContent = '开始抓取';
        }
        if (deliverHint) deliverHint.textContent = error.message;
        toast('投递没启动：' + error.message);
        paint();
      });
    }

    if (startBtn) {
      startBtn.addEventListener('click', function () {
        var limitBox = document.getElementById('deliverLimit');
        var eligibleTarget = deliverTargetCount(limitBox && limitBox.value);
        launchDelivery('/api/deliver/start', { eligible_target: eligibleTarget });
      });
    }

    if (stopBtn) {
      stopBtn.addEventListener('click', function () {
        stopBtn.disabled = true;
        post('/api/deliver/stop', {}).then(function (data) {
          if (!data || !data.ok) throw new Error((data && data.error) || '停不了');
          holdHint('已请求停止，等这一条收尾…');
        }).catch(function (error) {
          stopBtn.disabled = false;
          toast('停止失败：' + error.message);
        });
      });
    }

    // 按当前选择的平台打开应聘页，页面复用由后台处理。
    var openBtn = document.getElementById('deliverOpenBtn');
    if (openBtn) {
      openBtn.addEventListener('click', function () {
        var label = openBtn.textContent;
        var api = window.deliverPlatformApi || {};
        var labels = api.labels || { boss: 'BOSS直聘' };
        var platforms = (api.selected ? api.selected() : ['boss']);
        if (!platforms.length) platforms = ['boss'];
        var names = platforms.map(function (key) { return labels[key] || key; });
        openBtn.disabled = true;
        openBtn.textContent = '正在打开…';
        post('/api/deliver/open', { platforms: platforms }).then(function (data) {
          if (!data || !data.ok) throw new Error((data && data.error) || '打不开');
          var opened = (data.opened || []).map(function (key) { return labels[key] || key; });
          var message;
          if (data.started) {
            message = '应聘浏览器已启动，打开了：' + names.join('、');
          } else if (opened.length) {
            message = '新开了 ' + opened.length + ' 个页面：' + opened.join('、')
              + (opened.length < names.length ? '（其余已在，切到前台）' : '');
          } else {
            message = '已切到：' + names.join('、');
          }
          message += '；登录后回来开始抓取。';
          holdHint(message);
        }).catch(function (error) {
          // 404 基本只有一个原因：服务还跑着改这个接口之前的那份代码。
          var reason = error && error.status === 404
            ? '服务还是旧代码，重启一次控制台再试'
            : (error && error.message ? error.message : String(error));
          holdHint(reason);
          toast('打开应聘页失败：' + reason);
        }).finally(function () {
          openBtn.disabled = false;
          openBtn.textContent = label;
        });
      });
    }

    pollRun();
    // 空闲兜底：运行不是从本页发起时（脚本点火 / 另一个会话启动），
    // 页面加载时那一次 pollRun 查不到，之后就没人再看运行状态——
    // 岗位一个个入库，表格却纹丝不动，只能手动刷新。
    // 空闲时每 5 秒看一眼；发现 running 后 pollRun 自己切 2 秒节奏，这里就不重复拉。
    setInterval(function () {
      if (!runTimer) pollRun();
    }, 5000);
  })();
  // 招聘端人工审核开关，保存在后端。
  wireReviewSettings();
  // 平时不探浏览器：只在跑任务时（poll / 跟随交流轮询里）顺手看一眼。
  api('/api/state').then(function (data) {
    RC.setConnection(true, data.browser && data.browser.attached
      ? '本地脚本：已连接（' + data.browser.page + '）'
      : '本地脚本：已连接（浏览器未就绪）');
    fillConfig(data.config || {});
    paint(data.run || {});
    if ((data.run || {}).running) startPolling();
    pullLogs();
    setInterval(pullLogs, 4000);
  }).catch(function () {
    RC.setConnection(false, '本地脚本：未连接');
  });
})();
