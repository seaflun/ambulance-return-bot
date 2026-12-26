import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';

const sites = {
  duty_work_log: '勤務紀錄',
  vehicle_mileage: '車輛里程',
  fuel_record: '加油紀錄',
  consumables: '耗材',
  disinfection: '消毒',
  volunteer_assist: '民力',
};

export const labels = Object.freeze({
  ...sites,
  worker_error: '救護工作程序',
  login: '值班登入',
  tool: '值班工具',
  notice: '通報收取',
  action: '值班登打',
  desktop_error: '值班台',
});

function timestamp(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?$/.test(value)) return NaN;
  return Date.parse(/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : value + '+08:00');
}

function identifier(...parts) {
  return createHash('sha256').update(JSON.stringify(parts)).digest('hex').slice(0, 24);
}

// Only explicit rejections are notification-only. Never export diagnostic text.
function credentialsRejected(...records) {
  const codes = new Set(['invalid_credentials', 'comparison_invalid_credentials', 'oa_credentials_rejected',
    'account_sso_rejected', 'DutyCredentialsRejectedError', 'VehicleAccountRejectedError']);
  const rejected = /^(?:(?:消防勤務)?(?:自動)?登入失敗[：:] *)?(?:(?:帳密|帳號(?:或|與|及|\/|、)?密碼|密碼)(?:有誤|錯誤|不正確)|invalid credentials|(?:invalid|incorrect) password)(?:[，,。 ]*(?:已停止登入|已自動登出|請重新登入|請確認後再重新登入))*[。.!！]?$/i;
  return records.some(row => row && (
    ['error_code', 'reason_code', 'exception_type', 'failure_code'].some(key => codes.has(row[key])) ||
    ['error', 'failure_reason', 'detail'].some(key => typeof row[key] === 'string' &&
      row[key].length <= 256 && rejected.test(row[key].trim()))));
}

function classify(...fields) {
  const text = fields.filter(field => typeof field === 'string').map(field => field.slice(0, 2048)).join(' ');
  if (/ERR_(?:NAME_NOT_RESOLVED|CONNECTION|INTERNET)|network|connection refused|網路|連線失敗/i.test(text)) return 'network';
  if (/NoSuchElement|selector|找不到元素|定位元素失敗/i.test(text)) return 'selector';
  if (/timeout|timed out|逾時|超時/i.test(text)) return 'timeout';
  if (/回查|核對失敗|verify|verification failed/i.test(text)) return 'verify';
  if (/登入|帳密|login|sign in/i.test(text)) return 'login';
  return 'unknown';
}

function desktop(data, warn) {
  if (!Array.isArray(data.events)) throw new Error('值班格式無效');
  const events = [];
  for (const event of data.events) {
    if (!event || typeof event !== 'object') {
      warn();
      continue;
    }
    const type = event.record_type;
    if (!['error', 'login_failed'].includes(type) &&
        !(typeof event.status === 'string' && /fail|error|失敗/i.test(event.status))) continue;
    const at = timestamp(event.last_occurred_at || event.occurred_at);
    if (!Number.isFinite(at) || typeof event.event_id !== 'string' || !event.event_id) {
      warn();
      continue;
    }
    let kind = 'desktop_error';
    if (type === 'login_failed' || event.trigger_type === 'login') kind = 'login';
    else if (type === 'notice_collection') kind = 'notice';
    else if (type === 'tool_action_finished') kind = 'tool';
    else if (type === 'action_result') kind = 'action';
    const count = Number.isSafeInteger(event.repeat_count) && event.repeat_count > 0 ? event.repeat_count : 1;
    let issue = kind === 'login' ? 'login' : classify(event.status, event.error, event.snapshot?.failure_stage);
    if (issue !== 'verify' && credentialsRejected(event, event.snapshot, event.snapshot?.login_diagnostic,
        event.snapshot?.daily_vehicle_report)) issue = 'credentials';
    events.push({ id: identifier('desktop', event.event_id), at, area: 'desktop', kind, issue, count });
  }
  return events;
}

function worker(data, warn) {
  const taskId = data.task?.task_id;
  if (typeof taskId !== 'string' || !taskId) throw new Error('任務格式無效');
  const events = [];
  for (const kind of Object.keys(sites)) {
    const site = data.site_statuses?.[kind];
    const status = site?.status;
    if (typeof status !== 'string' || !/failed|error/i.test(status) || /_saved$|waiting_confirmation/.test(status)) continue;
    const at = timestamp(site.updated_at || data.updated_at);
    if (!Number.isFinite(at)) {
      warn();
      continue;
    }
    const detail = typeof site.detail === 'string' ?
      site.detail.slice(0, 2048).replace(/登入帳號[：:][^。\n]*(?:。|$)/g, '') : '';
    let issue = classify(status, site.failure_stage, site.failure_reason, detail, site.exception_type);
    if (kind === 'vehicle_mileage' && (site.exception_type === 'mileage_sequence' ||
        /PPE (里程倒退|單趟行駛|後一筆預計行駛|里程未銜接|行駛距離不符，相差) [0-9]{1,12} 公里（紀錄 [0-9]{1,12}）。/.test(detail) ||
        String(site.failure_reason).includes('前後正式里程不連續') ||
        (site.failure_stage === '核對前後里程' && issue === 'unknown'))) issue = 'verify';
    if (issue !== 'verify' && credentialsRejected({ ...site, detail })) issue = 'credentials';
    events.push({ id: identifier('worker', taskId, kind, status, at), at, area: 'worker', kind, issue, count: 1 });
  }
  if (!events.length && ['failed', 'worker_failed'].includes(data.overall_status)) {
    const at = timestamp(data.worker_queue?.completed_at || data.updated_at);
    if (!Number.isFinite(at)) warn();
    else events.push({ id: identifier('worker', taskId, at), at, area: 'worker', kind: 'worker_error', issue: 'unknown', count: 1 });
  }
  return events;
}

async function directory(path) {
  const stat = await fs.lstat(path);
  if (stat.isSymbolicLink() || !stat.isDirectory()) throw new Error('來源目錄無效');
}

async function load(path, stat) {
  const file = await fs.open(path, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
  try {
    const opened = await file.stat();
    if (!opened.isFile() || opened.ino !== stat.ino || opened.dev !== stat.dev) throw new Error('來源已更換');
    return JSON.parse((await file.readFile('utf8')).replace(/^\uFEFF/, ''));
  } finally {
    await file.close();
  }
}

export function createScanner(root, warn = () => {}) {
  const base = resolve(root);
  const parents = [];
  for (let dir = base; dir !== dirname(dir); dir = dirname(dir)) parents.unshift(dir);
  let cache = new Map();

  return async function scan(sinceMs) {
    const found = [];
    const next = new Map();
    try {
      for (const dir of parents) await directory(dir);
    } catch {
      warn();
      return [];
    }

    async function scanFolder(folder, pattern, parse) {
      const dir = join(base, folder);
      try {
        await directory(dir);
        const entries = (await fs.readdir(dir)).filter(name => pattern.test(name)).values();
        // SMB 只允許少量並行讀取。快取僅保留中繼資料與去識別後的事件。
        async function readEntries() {
          for (const name of entries) {
            try {
              const path = join(dir, name);
              const stat = await fs.lstat(path);
              if (!stat.isFile() || stat.isSymbolicLink()) continue;
              if (stat.size > 64 * 1024 * 1024) {
                warn();
                continue;
              }
              const key = [stat.ino, stat.size, stat.mtimeMs, stat.ctimeMs].join(':');
              const known = cache.get(path);
              const events = known?.key === key ? known.events : parse(await load(path, stat), warn);
              next.set(path, { key, events });
              for (const event of events) {
                if (event.at >= sinceMs) found.push({ ...event });
              }
            } catch {
              warn();
            }
          }
        }
        await Promise.all(Array.from({ length: 4 }, readEntries));
      } catch {
        warn();
      }
    }

    await scanFolder('sinposmart', /^\d{4}-\d\d-\d\d\.json$/, desktop);
    await scanFolder('tasks', /^[\p{L}\p{N}_-][\p{L}\p{N}_.-]{0,127}\.json$/u, worker);
    cache = next;
    return found.sort((a, b) => a.at - b.at);
  };
}
