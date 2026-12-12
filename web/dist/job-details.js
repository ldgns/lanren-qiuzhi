(function () {
  var DIM_TEXT = {
    core_duty: '核心职责',
    must_skills: '必备技能',
    experience: '经验背景',
    nice_to_have: '偏好项'
  };
  var DECISION_TEXT = { PASS: '建议申请', REVIEW: '正式申请待确认', REJECT: '不建议申请' };
  var FIELD_TEXT = {
    direction: '发展方向', profile_basis: '已有基础', jd_quote: '岗位原文', next_step: '下一步',
    recruitment_channel: '招聘渠道', relationship: '用工关系', contract_employer: '合同签约方',
    client_company: '服务客户', is_major_client: '是否大厂客户', basis: '判断依据',
    identity_status: '招聘身份', identity_check: '身份核查依据',
    reputation_status: '网上评价', public_feedback: '公开评价', negative_findings: '负面信息',
    risk: '招聘风险', risk_level: '风险等级', risk_signals: '风险线索', pending_checks: '待确认',
    salary_terms: '薪资口径', work_hours: '作息', assessment: '与期望的比较',
    salary_dimension: '旧版薪资维度', entry_summary: '资格判断',
    status: '核实状态', rules: '申请规则', trigger: '触发动作', scope: '适用范围',
    source: '来源', next_eligible_date: '下次可申请日期', subject: '主体', finding: '核查结果',
    date: '日期', url: '链接', summary: '摘要', reason: '原因', skill: '技能',
    action: '建议动作', priority_reason: '优先调整原因', edits: '调整项',
    location: '修改位置', suggestion: '建议', draft: '改写示例', apply_timing: '建议申请时机'
  };
  var SOURCE_CATEGORY_TEXT = {
    job_listing: '岗位原文', identity: '招聘身份', reputation: '网上评价', recruitment_risk: '招聘风险'
  };
  var SOURCE_ACCESS_TEXT = {
    opened: '已打开原页', search_result: '仅看到搜索结果', blocked: '原页无法打开'
  };

  function esc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function detailText(value) {
    if (typeof value === 'string') return value.trim();
    if (typeof value === 'number') return String(value);
    if (typeof value === 'boolean') return value ? '是' : '否';
    if (Array.isArray(value)) return value.map(detailText).filter(Boolean).join(' · ');
    if (!value || typeof value !== 'object') return '';
    return Object.keys(value).map(function (key) {
      var text = detailText(value[key]);
      return text ? (FIELD_TEXT[key] || key) + ' ' + text : '';
    }).filter(Boolean).join(' · ');
  }

  function section(title, content) {
    return content ? '<div><div class="block-title">' + esc(title) + '</div>' + content + '</div>' : '';
  }

  function listContent(values) {
    if (!Array.isArray(values)) return '';
    var items = values.map(detailText).filter(Boolean);
    return items.length ? '<ul class="list">' + items.map(function (item) {
      return '<li>' + esc(item) + '</li>';
    }).join('') + '</ul>' : '';
  }

  function listSection(title, values) {
    return section(title, listContent(values));
  }

  function factsSection(title, value) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return '';
    var rows = Object.keys(value).map(function (key) {
      var items = key === 'pending_checks' ? listContent(value[key]) : '';
      var content = items || esc(detailText(value[key]));
      return content ? '<dt>' + esc(FIELD_TEXT[key] || key) + '</dt><dd>' + content + '</dd>' : '';
    }).join('');
    return section(title, rows ? '<dl class="facts">' + rows + '</dl>' : '');
  }

  function safeSourceUrl(source) {
    try {
      var url = new URL(source.url);
      if (url.protocol === 'http:' || url.protocol === 'https:') return url;
    } catch (error) { /* 没有有效链接时仍显示来源说明 */ }
    return null;
  }

  function sourceSection(values) {
    if (!Array.isArray(values)) return '';
    var rows = values.map(function (source) {
      if (!source || typeof source !== 'object') return '';
      var category = Object.prototype.hasOwnProperty.call(SOURCE_CATEGORY_TEXT, source.category)
        ? SOURCE_CATEGORY_TEXT[source.category] : detailText(source.topic);
      var title = [category, detailText(source.subject)].filter(Boolean).join(' · ');
      var url = safeSourceUrl(source);
      var label = url
        ? '<a href="' + esc(url.href) + '" target="_blank" rel="noopener noreferrer">' +
          esc(title || url.hostname) + '</a>'
        : esc(title);
      var finding = esc(detailText(source.finding));
      var date = esc(detailText(source.date));
      if (!label && !finding && !date) return '';
      var access = Object.prototype.hasOwnProperty.call(SOURCE_ACCESS_TEXT, source.access)
        ? SOURCE_ACCESS_TEXT[source.access] : '访问情况未记录';
      return '<li>' + [label, access, finding, date].filter(Boolean).join(' · ') + '</li>';
    }).join('');
    return section('核查来源', rows ? '<ul class="list">' + rows + '</ul>' : '');
  }

  function salarySection(job) {
    var conditions = job.salary_and_conditions;
    var assessment = conditions && conditions.assessment;
    var salaryDimension = (job.dimensions || {}).salary_terms;
    return factsSection('薪资与作息', {
      salary_terms: (typeof conditions === 'string' ? conditions : conditions && conditions.salary_terms) || job.salary,
      work_hours: job.work_hours,
      assessment: assessment,
      salary_dimension: assessment ? '' : salaryDimension,
      pending_checks: conditions && conditions.pending_checks
    });
  }

  function favorableRisk(value) {
    return /^(未发现明确线索|未发现明显风险|未发现风险|无明显风险|无风险|低风险|low|safe|clear|none)$/i.test(detailText(value));
  }

  function companySection(job) {
    var review = job.company_review;
    if (!review || typeof review !== 'object' || Array.isArray(review) || !Object.keys(review).length) {
      return section('公司核查', '<div class="reason">暂无公司核查记录。</div>');
    }
    var sources = Array.isArray(job.sources) ? job.sources : [];
    var riskCovered = review.identity_status === '主体可查' && sources.some(function (source) {
      return source && source.category === 'recruitment_risk' && source.access === 'opened' && safeSourceUrl(source);
    });
    var risk = review.risk || review.risk_level || '未记录';
    var facts = Object.assign({
      identity_status: '', identity_check: '',
      reputation_status: '', public_feedback: [], negative_findings: [],
      risk: '', risk_signals: [], pending_checks: []
    }, review);
    facts.identity_status = facts.identity_status || '旧记录未分项留证';
    facts.reputation_status = facts.reputation_status || '未记录核查';
    facts.risk = favorableRisk(risk) && !riskCovered ? '待核实（旧记录未分项留证）' : risk;
    delete facts.risk_level;
    return factsSection('公司核查', facts);
  }

  window.compareJobRecency = function (a, b) {
    var aTime = a.scraped_at || a.created_at || '';
    var bTime = b.scraped_at || b.created_at || '';
    return bTime.localeCompare(aTime);
  };

  window.jobScrapedAtLabel = function (job) {
    var timestamp = job && typeof job.scraped_at === 'string' ? job.scraped_at.trim() : '';
    if (timestamp) return '抓取时间 ' + timestamp;
    var recorded = job && typeof job.created_at === 'string' ? job.created_at.trim() : '';
    return recorded ? '记录时间 ' + recorded : '时间未记录';
  };

  window.renderJobDetailSections = function (job, jdOpen) {
    var entry = job.entry_requirements;
    var categorized = entry && typeof entry === 'object' && !Array.isArray(entry);
    var entryFacts = categorized ? { entry_summary: entry.summary, pending_checks: entry.pending_checks } : null;
    var dims = job.dimensions || {};
    var dimHtml = Object.keys(DIM_TEXT).filter(function (key) { return !!dims[key]; }).map(function (key) {
      var value = detailText(dims[key]);
      return '<div class="dim"><em>' + DIM_TEXT[key] + '</em><b class="' + esc(value) + '">' + esc(value) + '</b></div>';
    }).join('');
    var advice = [DECISION_TEXT[job.decision], job.suggestion].filter(Boolean).join(' · ');
    var skills = Array.isArray(job.skill_gaps) && job.skill_gaps.length ? job.skill_gaps : job.skills_to_add;
    var missingItems = Array.isArray(job.missing) ? job.missing : [];
    var companyNotes = missingItems.filter(function (item) {
      return typeof item === 'string' && /^公司背景\s*[（(:：]/.test(item);
    });
    var otherMissing = missingItems.filter(function (item) { return !companyNotes.includes(item); });

    return section('判定理由',
      job.reason ? '<div class="reason">' + esc(job.reason) + '</div>' : '') +
      listSection('判定证据', job.evidence) +
      factsSection('高参考优先级 · 发展笔记', job.career_reference) +
      section('能力维度', dimHtml ? '<div class="dims">' + dimHtml + '</div>' : '') +
      factsSection('入场条件', entryFacts) +
      listSection('简历可补充信息', job.resume_gaps) +
      listSection('可发展技能', skills) +
      salarySection(job) +
      (job.reference_only ? section('本轮用途', '高于本轮可接受薪资上限，仅作发展参考') : '') +
      factsSection('招聘与用工', job.employment) +
      companySection(job) +
      factsSection('申请限制', job.application_rules) +
      listSection('人工确认事项', job.review_reasons) +
      section('正式申请建议', advice ? '<div class="suggest">' + esc(advice) + '</div>' : '') +
      factsSection('简历优化', job.resume_optimization) +
      sourceSection(job.sources) +
      listSection('其他待确认事项', otherMissing) +
      listSection('公司备注', companyNotes) +
      (job.jd_text ? '<details data-jd="' + esc(job.job_id) + '"' + (jdOpen ? ' open' : '') +
        '><summary>查看 JD 全文（' + job.jd_text.length + ' 字）</summary><div class="jd">' + esc(job.jd_text) + '</div></details>' : '');
  };
})();
