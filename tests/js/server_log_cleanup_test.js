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
function check(name, cond, detail) {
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

check('canRun false without preview', slc.canRun(null) === false);
check('canRun false without hash', slc.canRun({ dry_run: true }) === false);
check('canRun true with hash', slc.canRun({ plan_hash: 'sha256:x', dry_run: true }) === true);
check('canRun false after executed', slc.canRun({ plan_hash: 'sha256:x', dry_run: false }) === false);

check('fmtBytes B', slc.fmtBytes(512) === '512 B');
check('fmtBytes MB', slc.fmtBytes(3 * 1024 * 1024) === '3 MB');
check('fmtBytes zero', slc.fmtBytes(0) === '0 B');

if (failures.length) {
  console.error('FAIL: server_log_cleanup');
  failures.forEach(f => console.error(' - ' + f));
  process.exit(1);
}
console.log('PASS: server_log_cleanup (' + 18 + ' checks)');