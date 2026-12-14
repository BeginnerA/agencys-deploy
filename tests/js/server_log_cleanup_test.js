// server_log_cleanup.js 纯函数无头用例（无浏览器）
// 运行：node tests/js/server_log_cleanup_test.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ctx = { console, window: {}, Date };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '../../webapp/static/js/pages/server_log_cleanup.js'),
  'utf8'), ctx);
const slc = ctx.window.serverLogCleanup;

const failures = [];
let total = 0;
function check(name, cond, detail) {
  total += 1;
  if (!cond) failures.push(name + (detail !== undefined ? ': ' + detail : ''));
}

const scope = slc.buildScope({ project_id: '1', env_id: '2',
  service_id: '', server_id: '4' });
check('buildScope keeps ids', scope.project_id === 1 && scope.env_id === 2
  && scope.server_id === 4);
check('buildScope omits empty', !('service_id' in scope));
check('buildScope empty form', Object.keys(slc.buildScope({})).length === 0);

const payload = slc.buildScanPayload(scope,
  { include_container: true, include_journal: false });
check('payload options', payload.options.include_container === true
  && payload.options.include_journal === false);
const keys = JSON.stringify(payload);
check('payload has no path fields', !/path|clear_log_dir|log_path/.test(keys), keys);

const sum = slc.summarize({ summary: { targets: 3, files: 12,
  bytes: 1536, reclaimable_bytes: 5 * 1024 * 1024 * 1024, skipped: 2 } });
check('summarize counts', sum.targets === 3 && sum.files === 12 && sum.skipped === 2);
check('summarize chinese units', sum.text.indexOf('1.5 KB') >= 0
  && sum.text.indexOf('GB') >= 0, sum.text);

const rows = slc.renderTargetRows({ hosts: [{ host: '10.0.0.8', ssh_port: 22,
  targets: [{ type: 'host_dir', path: '/data/<script>alert(1)</script>',
    services: ['a'], envs: ['prod'], status: 'ok', files: 2,
    bytes: 1024, reclaimable_bytes: 512, oldest_ts: 1, newest_ts: 2 }] }] });
check('render escapes html', rows.indexOf('<script>') < 0
  && rows.indexOf('&lt;script&gt;') >= 0, rows);
check('render has status', rows.indexOf('可清理') >= 0);
const warnRows = slc.renderTargetRows({ hosts: [{ host: '10.0.0.8', ssh_port: 22,
  targets: [{ type: 'host_dir', path: '/data/logs', services: ['a'], envs: ['prod'],
    status: 'error', warnings: ['无法识别的扫描输出: <b>x</b>'] }] }] });
check('render warnings escaped', warnRows.indexOf('无法识别') >= 0
  && warnRows.indexOf('<b>') < 0 && warnRows.indexOf('&lt;b&gt;') >= 0, warnRows);

const jtext = slc.journalImpactText();
check('journal impact text', jtext.indexOf('整机') >= 0
  && jtext.indexOf('默认关闭') >= 0 && jtext.indexOf('不能按 unit') >= 0, jtext);

const runnable = { plan_hash: 'sha256:x', dry_run: true,
  summary: { reclaimable_bytes: 1024 } };
const zeroQuota = { plan_hash: 'sha256:x', dry_run: true,
  summary: { reclaimable_bytes: 0 } };
check('canRun false without preview', slc.canRun(null) === false);
check('canRun false without hash', slc.canRun({ dry_run: true }) === false);
check('canRun true with hash and reclaimable',
  slc.canRun(runnable, false) === true);
check('canRun false after executed',
  slc.canRun({ plan_hash: 'sha256:x', dry_run: false,
    summary: { reclaimable_bytes: 1024 } }) === false);
check('canRun false with zero reclaimable and no journal',
  slc.canRun(zeroQuota, false) === false);
check('canRun true with zero reclaimable but journal',
  slc.canRun(zeroQuota, true) === true);
check('canRun true with reclaimable',
  slc.canRun(runnable, false) === true);

const oldest = Math.floor(Date.now() / 1000) - 7 * 86400 + 240;
const reasonPreview = {
  plan_hash: 'sha256:x', dry_run: true,
  summary: { reclaimable_bytes: 0 },
  settings: { server_log_retention_days: 7, server_log_max_file_mb: 100 },
  hosts: [{ host: '10.0.0.9', ssh_port: 22, targets: [
    { type: 'host_dir', status: 'ok', files: 2, oldest_ts: oldest }] }]
};
const blockReason = slc.runBlockReason(reasonPreview, false);
check('block reason explains retention policy',
  blockReason.indexOf('最早文件') >= 0
  && blockReason.indexOf('7 天保留期') >= 0
  && blockReason.indexOf('100 MB') >= 0
  && blockReason.indexOf('截断阈值') >= 0
  && blockReason.indexOf('分钟') >= 0, blockReason);
check('block reason has no internal field names',
  !/reclaimable|eligible|dry_run|plan_hash/i.test(blockReason), blockReason);
check('block reason empty when journal selected',
  slc.runBlockReason(zeroQuota, true) === '');
check('canRun false matches zero reason',
  slc.canRun(reasonPreview, false) === false);

check('fmtBytes B', slc.fmtBytes(512) === '512 B');
check('fmtBytes MB', slc.fmtBytes(3 * 1024 * 1024) === '3 MB');
check('fmtBytes zero', slc.fmtBytes(0) === '0 B');

// ---- 抽屉交互态：在飞禁用/文案与执行后重扫灰态 ----
function makeEl() {
  return { value: '', checked: false, disabled: false, textContent: '',
    innerHTML: '', style: {}, onclick: null, onchange: null };
}
const els = {};
['slcProject', 'slcEnv', 'slcService', 'slcServer', 'slcIncludeContainer',
  'slcIncludeJournal', 'slcJournalImpact', 'slcScan', 'slcSummary', 'slcPreview',
  'slcJournalConfirm', 'slcRetention', 'slcMaxMb', 'slcJournalAge',
  'slcJournalSize', 'slcSettingsContainer', 'slcSettingsJournal',
  'slcSettingsAuto', 'slcSaveSettings', 'slcRun'].forEach(function (id) {
  els[id] = makeEl();
});
els.slcRun.disabled = true; // 对齐 HTML 初始 disabled
ctx.document = { getElementById: function (id) { return els[id] || null; } };
ctx.openDrawer = function () {};
ctx.toastError = function () {};
ctx.toastSuccess = function () {};
ctx.confirmDialog = function () { return Promise.resolve(true); };
const scanQueue = [];
let runDeferred = null;
ctx.api = function (url) {
  if (url.indexOf('/api/logs/server-cleanup/settings') === 0) {
    return Promise.resolve({
      server_log_retention_days: 7, server_log_max_file_mb: 100,
      server_log_journal_max_age_days: 7, server_log_journal_max_size_mb: 0,
      server_log_include_container: true, server_log_include_journal: false,
      server_log_auto_enabled: false
    });
  }
  if (url.indexOf('/api/logs/server-cleanup/targets') === 0) {
    return Promise.resolve({ environments: [], services: [] });
  }
  if (url.indexOf('/api/logs/server-cleanup/scan') === 0) {
    const next = scanQueue.shift();
    return next instanceof Error ? Promise.reject(next) : Promise.resolve(next);
  }
  if (url.indexOf('/api/logs/server-cleanup/run') === 0) {
    return runDeferred.promise;
  }
  return Promise.reject(new Error('unexpected ' + url));
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise(function (res, rej) { resolve = res; reject = rej; });
  return { promise: promise, resolve: resolve, reject: reject };
}
function flush() {
  return new Promise(function (resolve) { setTimeout(resolve, 0); });
}
function within(promise, ms, label) {
  let timer;
  return Promise.race([
    promise,
    new Promise(function (_, reject) {
      timer = setTimeout(function () { reject(new Error(label + ' timeout')); }, ms);
    })
  ]).finally(function () { clearTimeout(timer); });
}
function previewWith(reclaimable) {
  return {
    plan_hash: 'sha256:flow', dry_run: true,
    settings: { server_log_retention_days: 7, server_log_max_file_mb: 100 },
    summary: { targets: 1, files: 1, bytes: 1024,
      reclaimable_bytes: reclaimable, skipped: 0 },
    hosts: [{ host: '10.0.0.9', ssh_port: 22, targets: [{
      type: 'host_dir', status: 'ok', files: 1, bytes: 1024,
      reclaimable_bytes: reclaimable,
      oldest_ts: Math.floor(Date.now() / 1000) - 7 * 86400 + 240 }] }]
  };
}

async function flowTest() {
  await slc.open({ projects: [{ id: 1, name: 'p' }] });
  check('flow: run disabled before scan', els.slcRun.disabled === true);

  scanQueue.push(previewWith(0));
  await els.slcScan.onclick();
  check('flow: zero quota disables run', els.slcRun.disabled === true);
  check('flow: summary explains retention',
    els.slcSummary.textContent.indexOf('最早文件') >= 0
    && els.slcSummary.textContent.indexOf('截断阈值') >= 0,
    els.slcSummary.textContent);

  els.slcIncludeJournal.checked = true;
  els.slcIncludeJournal.onchange();
  check('flow: journal selection enables run', els.slcRun.disabled === false);
  check('flow: reason removed when runnable',
    els.slcSummary.textContent.indexOf('最早文件') < 0, els.slcSummary.textContent);

  // 清理请求在飞：禁用并显示「清理中…」；重扫失败时给明确提示
  runDeferred = deferred();
  scanQueue.push(new Error('rescan boom'));
  const failedRun = els.slcRun.onclick();
  await flush();
  check('flow: run disabled while in flight', els.slcRun.disabled === true);
  check('flow: label while in flight', els.slcRun.textContent === '清理中…',
    els.slcRun.textContent);
  runDeferred.resolve({ summary: { deleted_files: 0, truncated_files: 0,
    freed_bytes: 0 } });
  await within(failedRun, 2000, 'run with failed rescan');
  check('flow: rescan failure keeps run disabled', els.slcRun.disabled === true);
  check('flow: rescan failure tells user to rescan',
    els.slcSummary.textContent.indexOf('扫描失败') >= 0
    && els.slcSummary.textContent.indexOf('扫描预览') >= 0,
    els.slcSummary.textContent);
  check('flow: label restored after run', els.slcRun.textContent === '执行清理',
    els.slcRun.textContent);

  // 清理成功 + 重扫仍有可清理额度：按钮恢复可用
  els.slcIncludeJournal.checked = false;
  els.slcIncludeJournal.onchange();
  scanQueue.push(previewWith(1024));
  await els.slcScan.onclick();
  check('flow: quota enables run after rescan', els.slcRun.disabled === false);
  runDeferred = deferred();
  scanQueue.push(previewWith(1024));
  const okRun = els.slcRun.onclick();
  await flush();
  check('flow: second run disabled in flight', els.slcRun.disabled === true);
  runDeferred.resolve({ summary: { deleted_files: 1, truncated_files: 0,
    freed_bytes: 1024 } });
  await within(okRun, 2000, 'run with quota rescan');
  check('flow: run usable after successful rescan', els.slcRun.disabled === false);

  // 清理成功 + 重扫归零：置灰但仍给出保留策略原因（用户实测场景）
  scanQueue.push(previewWith(1024));
  await els.slcScan.onclick();
  runDeferred = deferred();
  scanQueue.push(previewWith(0));
  const zeroRun = els.slcRun.onclick();
  await flush();
  runDeferred.resolve({ summary: { deleted_files: 0, truncated_files: 0,
    freed_bytes: 0 } });
  await within(zeroRun, 2000, 'run with zero rescan');
  check('flow: zero quota after run stays disabled', els.slcRun.disabled === true);
  check('flow: zero quota after run explains reason',
    els.slcSummary.textContent.indexOf('最早文件') >= 0
    && els.slcSummary.textContent.indexOf('保留期') >= 0,
    els.slcSummary.textContent);
  check('flow: label restored after zero rescan',
    els.slcRun.textContent === '执行清理', els.slcRun.textContent);
}

function finish() {
  if (failures.length) {
    console.error('FAIL: server_log_cleanup');
    failures.forEach(f => console.error(' - ' + f));
    process.exit(1);
  }
  console.log('PASS: server_log_cleanup (' + total + ' checks)');
}

flowTest().then(finish, function (e) {
  failures.push('flow test crashed: ' + ((e && e.stack) || e));
  finish();
});