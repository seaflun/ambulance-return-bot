import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { join, resolve, sep } from 'node:path';
import test from 'node:test';

import { createScanner, labels } from '../scripts/sinpo-discord/source.mjs';

const root = resolve('synthetic-artifacts');
const since = Date.parse('2026-12-17T07:58:00+08:00');

function fixture(t) {
  const files = new Map();
  const links = new Set();
  const reads = [];
  const warnings = [];
  let version = 0;

  function put(name, data) {
    const text = typeof data === 'string' ? data : JSON.stringify(data);
    files.set(join(root, name), { text, version: ++version });
  }

  function stat(path) {
    const file = files.get(path);
    return {
      isSymbolicLink: () => links.has(path),
      isFile: () => Boolean(file),
      isDirectory: () => !file,
      ino: file?.version,
      size: file?.text.length,
      mtimeMs: since + (file?.version ?? 0),
    };
  }

  t.mock.method(fs, 'lstat', async path => stat(path));
  t.mock.method(fs, 'readdir', async dir =>
    Array.from(files.keys()).filter(path => path.startsWith(dir + sep))
      .map(path => path.slice(dir.length + 1)));
  t.mock.method(fs, 'open', async (path, mode) => {
    assert.equal(mode, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
    reads.push(path);
    return {
      stat: async () => stat(path),
      readFile: async () => files.get(path).text,
      close: async () => {},
    };
  });
  return { put, links, reads, warnings, scan: createScanner(root, (...args) => warnings.push(args)) };
}

test('里程核對失敗不因登入帳號前綴誤報', async t => {
  const { put, scan } = fixture(t);
  for (const [stage, reason, issue] of [['核對前後里程', '', 'verify'],
    ['', '本案里程與前後正式里程不連續', 'verify'], ['登入 PPE', '登入失敗', 'login'],
    ['核對前後里程', 'PPE 里程倒退 890 公里（紀錄 42）。', 'verify'],
    ['核對前後里程', '連線逾時', 'timeout'], ['核對前後里程', '登入失敗', 'login']]) {
    const site = { status: 'vehicle_mileage_failed', updated_at: '2026-12-17T10:00:00',
      detail: '登入帳號：里程=任務司機', failure_stage: stage, failure_reason: reason };
    put('tasks/sample.json', { task: { task_id: 'sample' }, site_statuses: { vehicle_mileage: site } });
    assert.equal((await scan(since))[0].issue, issue);
  }
});

test('勤務日跨八點，保留合併事件識別，不傳出原文', async t => {
  const { put, scan, warnings } = fixture(t);
  const event = {
    record_type: 'login_failed', event_id: 'sensitive-id', occurred_at: '2026-12-17T07:58:00',
    error: '@everyone secret', repeat_count: 3, user_id: 'secret',
  };
  put('sinposmart/2026-12-16.json', { events: [event, { ...event, occurred_at: '2026-12-17T07:57:59' }] });
  put('sinposmart/2026-12-17.json', { events: [
    { record_type: 'tool_action_finished', status: 'success', error: 'old timeout' },
  ] });
  const first = await scan(since);
  assert.equal(first.length, 1);
  const [{ id }] = first;
  assert.match(id, /^[0-9a-f]{24}$/);
  assert.deepEqual(first[0], { id, at: since, count: 3, kind: 'login', area: 'desktop', issue: 'login' });
  assert.ok(Object.isFrozen(labels));
  assert.match(labels.login, /登入/);
  event.last_occurred_at = '2026-12-17T07:59:30+08:00';
  event.repeat_count++;
  put('sinposmart/2026-12-16.json', { events: [event] });
  assert.deepEqual(await scan(since + 1), [{ ...first[0], at: since + 90_000, count: 4 }]);
  assert.deepEqual(warnings, []);
});

test('只看目前分站失敗，排除完成或等待，不重報過往失敗與整體狀態', async t => {
  const { put, scan, warnings } = fixture(t);
  const site = { status: 'vehicle_mileage_failed', failure_stage: '儲存後回查', updated_at: '2026-12-17T00:00:00Z' };
  const task = {
    task: { task_id: 'private-case' }, updated_at: '2026-12-17T12:00:00',
    overall_status: 'desktop_fast_completed_with_errors',
    site_statuses: {
      vehicle_mileage: { ...site, detail: '@everyone private' },
      duty_work_log: { ...site, status: 'completed_by_user' },
      disinfection: { ...site, status: 'waiting_confirmation' },
      fuel_record: { ...site, status: 'fuel_record_saved' },
      consumables: { ...site, updated_at: '2026-12-17T07:57:59' },
      secret: site, constructor: site,
    },
    site_attempts: { duty_work_log: [site] },
  };
  put('tasks/private-case.json', task);
  const result = await scan(since);
  assert.equal(result.length, 1);
  const [{ id }] = result;
  assert.match(id, /^[0-9a-f]{24}$/);
  assert.deepEqual(result, [{ id, kind: 'vehicle_mileage', area: 'worker', count: 1,
    at: since + 120_000, issue: 'verify' }]);
  task.updated_at = '2026-12-17T12:05:00';
  put('tasks/private-case.json', task);
  assert.deepEqual(await scan(since), result);
  task.site_statuses.vehicle_mileage.status = 'completed_by_user';
  put('tasks/private-case.json', task);
  assert.deepEqual(await scan(since), []);
  assert.deepEqual(warnings, []);
});

test('固定分類，含無分站工作程序失敗，未知內容不外傳', async t => {
  const { put, scan } = fixture(t);
  const occurred_at = '2026-12-17T08:05:00';
  const errors = [
    ['登入遭拒', 'login'], ['Login failed', 'login'],
    ['逾時', 'timeout'], ['TimeoutException', 'timeout'],
    ['找不到元素', 'selector'], ['NoSuchElementException', 'selector'],
    ['網路連線失敗', 'network'], ['ERR_NAME_NOT_RESOLVED', 'network'],
    ['回查失敗', 'verify'], ['verification failed', 'verify'],
    ['@everyone secret', 'unknown'],
  ];
  put('sinposmart/2026-12-17.json', { events: errors.map(([error], i) => ({
    record_type: 'action_result', event_id: String(i), status: 'failed', occurred_at, error,
  })) });
  put('tasks/work.json', {
    task: { task_id: 'private' }, overall_status: 'worker_failed', updated_at: '2026-12-17T08:06:00',
  });
  const result = await scan(since);
  assert.deepEqual(result.filter(e => e.kind === 'action').map(e => e.issue), errors.map(row => row[1]));
  assert.ok(result.some(e => e.kind === 'worker_error' && e.issue === 'unknown'));
  assert.doesNotMatch(JSON.stringify(result), /secret|private|everyone/);
});

test('截斷與壞檔只回報無參數警告，修復後補讀，不讀連結與其他檔', async t => {
  const { put, scan, reads, warnings, links } = fixture(t);
  const valid = JSON.stringify({ events: [
    null, { record_type: 'error', event_id: 'bad', occurred_at: 'invalid' },
    { record_type: 'error', event_id: 'valid', occurred_at: '2026-12-17T08:00:00' },
  ] });
  put('sinposmart/2026-12-17.json', '\uFEFF' + valid);
  put('sinposmart/2026-12-16.json', '{ "secret":');
  put('sinposmart/notice_verifications.json', valid);
  put('tasks/link.json', valid);
  links.add(join(root, 'tasks/link.json'));
  assert.equal((await scan(since)).length, 1);
  assert.equal(reads.length, 2);
  assert.ok(warnings.length > 0 && warnings.every(args => args.length === 0));
  put('sinposmart/2026-12-16.json', valid.replace('"valid"', '"valid2"'));
  assert.equal((await scan(since)).length, 2);
  assert.equal(reads.length, 3);
  links.add(join(root, 'sinposmart'));
  assert.deepEqual(await scan(since), []);
  links.add(root);
  assert.deepEqual(await scan(since), []);
  assert.equal(reads.length, 3);
});

test('大量任務再次掃描不重讀內容，暫時離線後能補回舊任務的新失敗', async t => {
  const { put, scan, reads, warnings } = fixture(t);
  for (let i = 0; i < 512; i++) {
    put('tasks/' + i + '.json', { task: { task_id: String(i) }, site_statuses: {} });
  }
  assert.deepEqual(await scan(since), []);
  assert.deepEqual(await scan(since), []);
  assert.equal(reads.length, 512);
  fs.lstat.mock.mockImplementationOnce(async () => { throw new Error('private path'); });
  assert.deepEqual(await scan(since), []);
  assert.deepEqual(warnings, [[]]);
  put('tasks/345.json', {
    task: { task_id: '345' },
    site_statuses: { consumables: {
      status: 'consumables_failed', updated_at: '2026-12-17T08:59:00', detail: 'TimeoutException',
    } },
  });
  assert.equal((await scan(since + 4_000_000)).length, 0);
  const events = await scan(since);
  assert.equal(events.length, 1);
  assert.equal(events[0].kind, 'consumables');
  assert.equal(events[0].issue, 'timeout');
  assert.equal(reads.length, 513);
});

test('本機來源保留明確的帳密拒絕分類，不誤判一般登入失敗', async t => {
  const { put, scan } = fixture(t);
  const stamp = '2026-12-17T10:00:00';
  put('sinposmart/2026-12-17.json', {events: [
    {event_id:'a',record_type:'login_failed',occurred_at:stamp,snapshot:{error_code:'invalid_credentials'}},
    {event_id:'b',record_type:'login_failed',occurred_at:stamp,error:'未確認是帳密錯誤'},
  ]});
  put('tasks/sample.json', {task:{task_id:'fixture'},site_statuses:{
    vehicle_mileage:{status:'vehicle_mileage_failed',updated_at:stamp,failure_reason:'帳密錯誤'},
  }});
  assert.deepEqual((await scan(since)).map(e=>e.issue).sort(), ['credentials','credentials','login']);
});
