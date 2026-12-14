// pages/server_log_cleanup.js — 日志中心「服务器日志清理」抽屉
// 直接操作受管服务器磁盘上的服务日志（clear_log_dir / 容器 json-file / journal），
// 与「保留设置」（平台已采集入库日志）并列且互不影响。
(function () {
  'use strict';

  function toId(value) {
    if (value === undefined || value === null || value === '') return null;
    const n = Number(value);
    return Number.isInteger(n) && n > 0 ? n : null;
  }

  // 表单值 → 作用域 ID；空值省略，绝不携带任何路径字段
  function buildScope(form) {
    const f = form || {};
    const out = {};
    const project = toId(f.project_id);
    if (project) out.project_id = project;
    ['env_id', 'service_id', 'server_id'].forEach(function (key) {
      const id = toId(f[key]);
      if (id) out[key] = id;
    });
    return out;
  }

  function buildScanPayload(scope, options) {
    const payload = Object.assign({}, scope || {});
    const opts = options || {};
    payload.options = {
      include_container: !!opts.include_container,
      include_journal: !!opts.include_journal
    };
    return payload;
  }

  function fmtBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return n + ' B';
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = n / 1024;
    let idx = 0;
    while (value >= 1024 && idx < units.length - 1) { value /= 1024; idx++; }
    const text = value >= 100 ? value.toFixed(0) : value.toFixed(1);
    return text.replace(/\.0$/, '') + ' ' + units[idx];
  }

  function fmtTs(ts) {
    const n = Number(ts) || 0;
    if (!n) return '-';
    try {
      return new Date(n * 1000).toLocaleString('zh-CN', { hour12: false });
    } catch (e) {
      return '-';
    }
  }

  function summarize(preview) {
    const s = (preview && preview.summary) || {};
    const out = {
      targets: Number(s.targets) || 0,
      files: Number(s.files) || 0,
      bytes: Number(s.bytes) || 0,
      reclaimable_bytes: Number(s.reclaimable_bytes) || 0,
      skipped: Number(s.skipped) || 0
    };
    out.text = '目标 ' + out.targets + ' 个 · 文件 ' + out.files + ' 个 · 总大小 '
      + fmtBytes(out.bytes) + ' · 可清理 ' + fmtBytes(out.reclaimable_bytes)
      + ' · 跳过 ' + out.skipped + ' 项';
    return out;
  }

  function escHtml(value) {
    return String(value === undefined || value === null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  const TYPE_CN = { host_dir: '宿主机目录', container: '容器日志', journal: 'systemd journal' };
  const STATUS_CN = {
    ok: '可清理', pending: '待扫描', disabled: '已停用', skipped: '跳过',
    error: '失败', partial: '部分失败'
  };

  function targetPath(t) {
    if (t.type === 'host_dir') return t.path || '';
    if (t.type === 'container') return t.log_path || ('容器 ' + (t.container_name || ''));
    return '整机 journal（' + ((t.units || []).join(', ') || '无单元') + '）';
  }

  function renderTargetRows(preview) {
    const hosts = (preview && preview.hosts) || [];
    const rows = [];
    hosts.forEach(function (h) {
      (h.targets || []).forEach(function (t) {
        const status = t.status || 'pending';
        const bytes = t.type === 'journal' ? (t.disk_usage_bytes || 0) : (t.bytes || 0);
        const reclaim = t.type === 'journal'
          ? (t.reclaimable_bytes || 0) : (t.reclaimable_bytes || 0);
        const files = t.type === 'host_dir' ? (t.files || 0)
          : (t.type === 'container' ? 1 : 1);
        const reason = t.reason ? ' title="' + escHtml(t.reason) + '"' : '';
        const warnings = (t.warnings || []).length
          ? '<div class="svc-cleanup-warn-inline">'
            + escHtml(t.warnings.join('；')) + '</div>'
          : '';
        rows.push('<tr>'
          + '<td>' + escHtml(TYPE_CN[t.type] || t.type || '-') + '</td>'
          + '<td>' + escHtml((h.host || '') + ':' + (h.ssh_port || 22)) + '</td>'
          + '<td>' + escHtml((t.services || []).join(', ') || '-') + '</td>'
          + '<td>' + escHtml((t.envs || []).join(', ') || '-') + '</td>'
          + '<td class="svc-cleanup-path">' + escHtml(targetPath(t)) + warnings + '</td>'
          + '<td>' + escHtml(files) + '</td>'
          + '<td>' + escHtml(fmtBytes(bytes)) + '</td>'
          + '<td>' + escHtml(fmtBytes(reclaim)) + '</td>'
          + '<td>' + escHtml(fmtTs(t.oldest_ts)) + '</td>'
          + '<td>' + escHtml(fmtTs(t.newest_ts)) + '</td>'
          + '<td' + reason + '>' + escHtml(STATUS_CN[status] || status) + '</td>'
          + '</tr>');
      });
    });
    if (!rows.length) {
      return '<tr><td colspan="11" class="empty-row">暂无目标</td></tr>';
    }
    return rows.join('');
  }

  function journalImpactText() {
    return '整机级 vacuum：将清理该主机上所有服务与系统日志，不能按 unit 精确删除；'
      + 'journal 清理默认关闭，必须勾选确认后才会执行。';
  }

  function fmtDuration(seconds) {
    let s = Math.max(0, Math.floor(Number(seconds) || 0));
    const days = Math.floor(s / 86400);
    s %= 86400;
    const hours = Math.floor(s / 3600);
    s %= 3600;
    const minutes = Math.max(1, Math.floor(s / 60));
    if (days > 0) return days + ' 天 ' + hours + ' 小时';
    if (hours > 0) return hours + ' 小时 ' + minutes + ' 分钟';
    return minutes + ' 分钟';
  }

  function oldestHostFileTs(preview) {
    let oldest = 0;
    ((preview && preview.hosts) || []).forEach(function (h) {
      ((h && h.targets) || []).forEach(function (t) {
        const ts = Number(t && t.oldest_ts) || 0;
        if (t && t.type === 'host_dir' && t.status === 'ok' && ts > 0
            && (!oldest || ts < oldest)) oldest = ts;
      });
    });
    return oldest;
  }

  // 0 额度时说明「为什么现在不能清」，而不是只把按钮置灰
  function noReclaimReason(preview) {
    if (summarize(preview).reclaimable_bytes > 0) return '';
    const st = (preview && preview.settings) || {};
    const days = Number(st.server_log_retention_days) || 0;
    const maxMb = Number(st.server_log_max_file_mb) || 0;
    const oldest = oldestHostFileTs(preview);
    const threshold = maxMb
      ? '文件大小未达 ' + maxMb + ' MB 截断阈值'
      : '文件大小未达截断阈值';
    if (!oldest || !days) {
      return '按当前保留策略暂无可清理文件：所选目标没有可清理的日志';
    }
    const expireAt = oldest + days * 86400;
    const remain = expireAt - Math.floor(Date.now() / 1000);
    if (remain > 0) {
      return '按当前保留策略暂无可清理文件：最早文件 ' + fmtTs(oldest)
        + '，将于 ' + fmtTs(expireAt) + ' 超过 ' + days + ' 天保留期（约 '
        + fmtDuration(remain) + '后）；' + threshold + '。';
    }
    return '按当前保留策略暂无可清理文件：最早文件 ' + fmtTs(oldest)
      + ' 已超过 ' + days + ' 天保留期，但为最新/活跃文件且' + threshold + '。';
  }

  function runBlockReason(preview, includeJournal) {
    if (!preview || !preview.plan_hash || preview.dry_run === false) {
      return '请先扫描预览';
    }
    if (includeJournal === undefined) {
      includeJournal = !!(preview.options && preview.options.include_journal);
    }
    if (includeJournal) return '';
    return noReclaimReason(preview);
  }

  function canRun(preview, includeJournal) {
    return runBlockReason(preview, includeJournal) === '';
  }

  function scopeFromForm() {
    return buildScope({
      project_id: document.getElementById('slcProject').value,
      env_id: document.getElementById('slcEnv').value,
      service_id: document.getElementById('slcService').value,
      server_id: document.getElementById('slcServer').value
    });
  }

  function optionsFromForm() {
    return {
      include_container: document.getElementById('slcIncludeContainer').checked,
      include_journal: document.getElementById('slcIncludeJournal').checked
    };
  }

  function errText(e) {
    const data = (e && e.data) || {};
    if (data.code === 'plan_changed') return '目标或设置已变化，请重新扫描后再执行';
    return data.message || (e && e.message) || '操作失败';
  }

  async function open(opts) {
    opts = opts || {};
    let projects = opts.projects || [];
    if (!projects.length) {
      projects = await api('/api/projects').catch(function () { return []; });
    }
    if (!projects.length) { toastError('请先创建项目'); return; }
    const projectId = Number(opts.projectId) || projects[0].id;
    let preview = null;
    let summaryBase = '';
    let running = false;
    let busyLabel = '';
    let targetsData = null;
    let settings = null;

    const bodyHTML = ''
      + '<div class="svc-cleanup-note">直接操作受管服务器磁盘上的服务日志；'
      + '平台已采集入库的日志请用「保留设置」清理。</div>'
      + '<div class="form-grid svc-cleanup-scope">'
      + '  <div class="field"><label for="slcProject">项目</label>'
      + '    <select id="slcProject">' + projects.map(function (p) {
        return '<option value="' + escHtml(p.id) + '"' + (p.id === projectId ? ' selected' : '')
          + '>' + escHtml(p.name || p.code || p.id) + '</option>';
      }).join('') + '</select></div>'
      + '  <div class="field"><label for="slcEnv">环境</label>'
      + '    <select id="slcEnv"><option value="">全部环境</option></select></div>'
      + '  <div class="field"><label for="slcService">服务</label>'
      + '    <select id="slcService"><option value="">全部服务</option></select></div>'
      + '  <div class="field"><label for="slcServer">服务器</label>'
      + '    <select id="slcServer"><option value="">全部服务器</option></select></div>'
      + '</div>'
      + '<div class="flex gap-3 svc-cleanup-options">'
      + '  <label><input type="checkbox" id="slcIncludeContainer" checked> 包含容器 json-file 日志</label>'
      + '  <label><input type="checkbox" id="slcIncludeJournal"> 包含 systemd journal</label>'
      + '</div>'
      + '<div class="svc-cleanup-warn" id="slcJournalImpact">' + escHtml(journalImpactText()) + '</div>'
      + '<div class="flex gap-3" style="margin:10px 0">'
      + '  <button class="btn primary" id="slcScan">扫描预览</button>'
      + '  <span class="muted" id="slcSummary"></span></div>'
      + '<div id="slcPreview"><div class="muted">尚未扫描</div></div>'
      + '<label class="svc-cleanup-confirm"><input type="checkbox" id="slcJournalConfirm">'
      + ' 我了解影响范围，本次包含 journal（整机 vacuum）</label>'
      + '<details class="svc-cleanup-settings"><summary>清理设置</summary>'
      + '  <div class="form-grid">'
      + '    <div class="field"><label for="slcRetention">日志保留天数</label>'
      + '      <input type="number" id="slcRetention" min="1" max="365"></div>'
      + '    <div class="field"><label for="slcMaxMb">单文件阈值（MB）</label>'
      + '      <input type="number" id="slcMaxMb" min="1" max="10240"></div>'
      + '    <div class="field"><label for="slcJournalAge">journal 保留天数</label>'
      + '      <input type="number" id="slcJournalAge" min="1" max="365"></div>'
      + '    <div class="field"><label for="slcJournalSize">journal 大小上限（MB，0=不限）</label>'
      + '      <input type="number" id="slcJournalSize" min="0" max="102400"></div>'
      + '  </div>'
      + '  <label><input type="checkbox" id="slcSettingsContainer"> 默认包含容器日志</label>'
      + '  <label><input type="checkbox" id="slcSettingsJournal"> 默认包含 journal</label>'
      + '  <label><input type="checkbox" id="slcSettingsAuto"> 每日自动清理</label>'
      + '  <div class="field-hint">容器日志截断只释放当前文件；长期方案是 Docker 日志轮转'
      + '（max-size/max-file）。自动清理包含 journal 时同样按整机 vacuum 执行。</div>'
      + '  <div class="flex gap-3" style="justify-content:flex-end">'
      + '    <button class="btn" id="slcSaveSettings">保存设置</button></div>'
      + '</details>'
      + '<div class="flex gap-3" style="justify-content:flex-end;margin-top:14px">'
      + '  <button class="btn danger ghost" id="slcRun" disabled>执行清理</button></div>';

    openDrawer({ title: '服务器日志清理', wide: true, body: bodyHTML });
    const byId = function (id) { return document.getElementById(id); };

    function fillSelect(select, items, labelFn) {
      const current = select.value;
      select.innerHTML = '<option value="">全部</option>' + items.map(function (item) {
        return '<option value="' + escHtml(item.id) + '">' + escHtml(labelFn(item)) + '</option>';
      }).join('');
      if (items.some(function (x) { return String(x.id) === current; })) select.value = current;
    }

    function fillTargets(data) {
      targetsData = data;
      fillSelect(byId('slcEnv'), data.environments || [], function (e) { return e.name; });
      fillSelect(byId('slcService'), data.services || [], function (s) {
        return s.name + (s.clear_log_dir_set ? '' : '（无日志目录）');
      });
      const servers = [];
      (data.environments || []).forEach(function (e) {
        (e.servers || []).forEach(function (s) {
          if (!servers.some(function (x) { return x.id === s.id; })) {
            servers.push({ id: s.id, label: s.host + ':' + s.ssh_port });
          }
        });
      });
      fillSelect(byId('slcServer'), servers, function (s) { return s.label; });
    }

    function fillSettings(s) {
      settings = s;
      byId('slcRetention').value = s.server_log_retention_days;
      byId('slcMaxMb').value = s.server_log_max_file_mb;
      byId('slcJournalAge').value = s.server_log_journal_max_age_days;
      byId('slcJournalSize').value = s.server_log_journal_max_size_mb;
      byId('slcSettingsContainer').checked = !!s.server_log_include_container;
      byId('slcSettingsJournal').checked = !!s.server_log_include_journal;
      byId('slcSettingsAuto').checked = !!s.server_log_auto_enabled;
      byId('slcIncludeContainer').checked = !!s.server_log_include_container;
      byId('slcIncludeJournal').checked = false; // 默认不包含 journal
    }

    async function loadForProject() {
      try {
        fillTargets(await api('/api/logs/server-cleanup/targets?project_id='
          + encodeURIComponent(byId('slcProject').value)));
      } catch (e) {
        toastError(errText(e));
      }
    }

    // 按钮可用性与摘要原因由同一判据驱动，避免只置灰不解释
    function renderRunState() {
      const journal = byId('slcIncludeJournal').checked;
      const reason = preview ? runBlockReason(preview, journal) : '';
      const journalLabel = byId('slcJournalConfirm').checked
        ? '执行清理（含 journal）' : '执行清理';
      byId('slcRun').disabled = running || !canRun(preview, journal);
      byId('slcRun').textContent = running ? busyLabel : journalLabel;
      if (summaryBase) {
        byId('slcSummary').textContent = (!running && reason)
          ? summaryBase + ' · ' + reason : summaryBase;
      }
    }

    function renderPreview(data) {
      preview = data;
      const sum = summarize(data);
      summaryBase = sum.text;
      const hasJournal = (data.hosts || []).some(function (h) {
        return (h.targets || []).some(function (t) { return t.type === 'journal'; });
      });
      byId('slcJournalImpact').style.display = hasJournal ? '' : 'none';
      byId('slcPreview').innerHTML = '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
        + '<th>类型</th><th>主机</th><th>服务</th><th>环境</th><th>路径/容器</th>'
        + '<th>文件数</th><th>总大小</th><th>可清理</th><th>最旧</th><th>最新</th>'
        + '<th>状态</th></tr></thead><tbody>' + renderTargetRows(data)
        + '</tbody></table></div>';
      renderRunState();
    }

    async function doScan() {
      const payload = buildScanPayload(scopeFromForm(), optionsFromForm());
      byId('slcScan').disabled = true;
      byId('slcScan').textContent = '扫描中...';
      try {
        renderPreview(await api('/api/logs/server-cleanup/scan', {
          method: 'POST', body: JSON.stringify(payload)
        }));
      } catch (e) {
        const msg = errText(e);
        toastError(msg);
        // 扫描失败时不能停留在无解释的灰态：摘要行明确提示需重新扫描
        preview = null;
        summaryBase = '扫描失败：' + msg + '；请点击「扫描预览」重试';
        renderRunState();
      } finally {
        byId('slcScan').disabled = false;
        byId('slcScan').textContent = '扫描预览';
      }
    }

    async function doRun() {
      if (!preview) { toastError('请先扫描预览'); return; }
      const journal = byId('slcIncludeJournal').checked;
      const reason = runBlockReason(preview, journal);
      if (reason) { toastError(reason); return; }
      const opts = optionsFromForm();
      const sum = summarize(preview);
      const journalText = opts.include_journal ? '，并包含整机 journal vacuum' : '';
      const ok = await confirmDialog(
        '将清理 ' + sum.targets + ' 个目标，预计释放 ' + fmtBytes(sum.reclaimable_bytes)
        + journalText + '。删除的服务器日志不可恢复，确认执行？', '执行服务器日志清理');
      if (!ok) return;
      running = true;
      busyLabel = '清理中…';
      renderRunState();
      try {
        const result = await api('/api/logs/server-cleanup/run', {
          method: 'POST',
          body: JSON.stringify(Object.assign(
            buildScanPayload(scopeFromForm(), opts), {
              plan_hash: preview.plan_hash,
              confirm: true,
              confirm_journal_scope: byId('slcJournalConfirm').checked,
              dry_run: false
            }))
        });
        const s = result.summary || {};
        toastSuccess('清理完成：删除 ' + (s.deleted_files || 0) + ' 个、截断 '
          + (s.truncated_files || 0) + ' 个，释放 '
          + fmtBytes((s.freed_bytes || 0) + (s.journal_freed_bytes || 0)));
        preview = null;
        summaryBase = '正在刷新预览…';
        busyLabel = '刷新预览…';
        renderRunState();
        await doScan();
      } catch (e) {
        toastError(errText(e));
      } finally {
        running = false;
        busyLabel = '';
        renderRunState();
      }
    }

    async function doSave() {
      const patch = {
        server_log_retention_days: Number(byId('slcRetention').value),
        server_log_max_file_mb: Number(byId('slcMaxMb').value),
        server_log_journal_max_age_days: Number(byId('slcJournalAge').value),
        server_log_journal_max_size_mb: Number(byId('slcJournalSize').value),
        server_log_include_container: byId('slcSettingsContainer').checked,
        server_log_include_journal: byId('slcSettingsJournal').checked,
        server_log_auto_enabled: byId('slcSettingsAuto').checked
      };
      try {
        fillSettings(await api('/api/logs/server-cleanup/settings', {
          method: 'PUT', body: JSON.stringify(patch)
        }));
        toastSuccess('服务器日志清理设置已保存');
      } catch (e) {
        toastError(errText(e));
      }
    }

    byId('slcProject').onchange = loadForProject;
    byId('slcScan').onclick = doScan;
    byId('slcRun').onclick = doRun;
    byId('slcSaveSettings').onclick = doSave;
    byId('slcIncludeJournal').onchange = renderRunState;
    byId('slcJournalConfirm').onchange = renderRunState;
    try {
      fillSettings(await api('/api/logs/server-cleanup/settings'));
      fillTargets(await api('/api/logs/server-cleanup/targets?project_id='
        + encodeURIComponent(byId('slcProject').value)));
    } catch (e) {
      toastError(errText(e));
    }
  }

  window.serverLogCleanup = {
    open: open,
    buildScope: buildScope,
    buildScanPayload: buildScanPayload,
    fmtBytes: fmtBytes,
    summarize: summarize,
    renderTargetRows: renderTargetRows,
    journalImpactText: journalImpactText,
    runBlockReason: runBlockReason,
    canRun: canRun
  };
})();