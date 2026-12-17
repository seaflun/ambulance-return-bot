import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { labels } from '../scripts/sinpo-discord/source.mjs';

function python(script) {
  const p = spawnSync(process.platform === 'win32' ? 'py' : 'python3', [
    '-I', '-B', '-X', 'utf8', '-c',
    "import runpy, json, sqlite3\nglobals().update(runpy.run_path('scripts/sinpo-discord/nas_sender.py'))\n" + script,
  ], { encoding: 'utf8', timeout: 10000, windowsHide: true });
  assert.equal(p.status, 0, p.stderr);
  return p.stdout.trim();
}

test('NAS 與本機分類一致，解析成功、待確認和已由本人完成不通知', () => {
  const result = JSON.parse(python(`
stamp='2026-12-17T12:51:18'
day={'events':[
 {'event_id':'private1','record_type':'login_failed','occurred_at':stamp,'user_id':'secret'},
 {'event_id':'private2','record_type':'action_result','status':'failed','occurred_at':stamp,'error':'回查 @everyone','repeat_count':2},
 {'event_id':'no','record_type':'action_result','status':'completed','occurred_at':stamp}]}
task={'task':{'task_id':'hidden'}, 'updated_at':stamp, 'site_statuses': {
 'vehicle_mileage':{'status':'vehicle_mileage_failed','detail':'TimeoutException private','updated_at':stamp},
 'duty_work_log':{'status':'completed_by_user'}, 'consumables':{'status':'consumables_waiting_confirmation'},
 'disinfection':{'status':'disinfection_saved'}}}
events=list(day_errors(day))+list(task_errors(task))
print(json.dumps([LABELS,events,render(events[1]),render(events[2],True)],ensure_ascii=False))
`));
  const [names, rows, alert, probe] = result;
  assert.deepEqual(names, labels);
  assert.deepEqual(rows.map(r => r.issue), ['login','verify','timeout']);
  assert.equal(rows[0].at, Date.parse('2026-12-17T12:51:18+08:00'));
  assert.equal(rows[1].count, 2);
  assert.doesNotMatch(JSON.stringify(result), /private|secret|hidden|@everyone/);
  assert.match(alert.components[0].components[0].custom_id, /^nas1:[a-f0-9]{24}:desktop:action:verify:2:\d{13}$/);
  assert.match(probe.components[0].components[0].custom_id, /^test1:[a-f0-9]{24}:worker:vehicle_mileage:timeout:1:\d{13}$/);
  assert.match(probe.content, /^【測試】/);
  assert.deepEqual(alert.allowed_mentions, { parse: [] });
});

test('NAS 以里程核對階段或原因優先於登入帳號前綴', () => {
  const result = JSON.parse(python(`
site=dict(status='vehicle_mileage_failed',updated_at='2026-12-17T10:00:00',detail='登入帳號：里程=任務司機')
task={'task':{'task_id':'private'},'site_statuses':{'vehicle_mileage':site}}
def issue(stage, reason):
    site.update(failure_stage=stage, failure_reason=reason)
    return next(task_errors(task))['issue']
print(json.dumps([issue('核對前後里程',''),issue('','本案里程與前後正式里程不連續'),issue('登入 PPE','登入失敗'),
                  issue('核對前後里程','連線逾時'),issue('核對前後里程','登入失敗')]))
`));
  assert.deepEqual(result, ['verify', 'verify', 'login', 'timeout', 'login']);
});

test('NAS 初次忽略舊案，只送一次，斷線及重啟不遺失待送項目', () => {
  python(`
db=sqlite3.connect(':memory:')
start=1700000000000
assert initialize(db,start)==start
def event(i,at):
    return dict(id=str(i)*24, area='desktop', kind='login', issue='login', count=1, at=at)
ingest(db,[event(1,start-10),event(2,start),event(2,start)],start,start)
assert pending(db)==1
def network(row):
    raise TimeoutError()
try: deliver(db,network)
except TimeoutError: pass
assert pending(db)==1
assert initialize(db,start+1000)==start
sent=[]
deliver(db,lambda row: sent.append(row) or '555555555555555555')
ingest(db,[event(2,start)],start,start+1000)
deliver(db,lambda row: sent.append(row) or '555555555555555555')
assert pending(db)==0 and len(sent)==1
`);
});

test('NAS 發送前核對 Bot、擁有者和私人頻道，錯誤時零寫入', () => {
  python(`
cfg=dict(app='1'*18,owner='2'*18,channel='3'*18,guild='4'*18,token='synthetic')
bot=dict(id=cfg['app'],username='SinpoSmart',bot=True)
rules=[dict(id=cfg['guild'],type=0,allow='0',deny='1024')]+[dict(id=cfg[k],type=1,allow='3072',deny='0') for k in ('owner','app')]
channel=dict(id=cfg['channel'],guild_id=cfg['guild'],type=0,permission_overwrites=rules)
roles=[dict(id=cfg['guild'],permissions='1024')]
client=Discord(cfg)
writes=[]
def api(path, body=None):
    if body is not None:
        writes.append(body)
        return dict(id='5'*18,channel_id=cfg['channel'],author=bot)
    if path.endswith('/@me'):return bot
    if '/channels/' in path:return channel
    if path.endswith('/roles'):return roles
    if '/members/' in path:return dict(roles=[])
    raise AssertionError()
client.api=api
sample=incident(['worker','sample'],now_ms(),'vehicle_mileage','verify')
assert client.publish(sample,True)=='5'*18
for obj,key,value in [(roles[0],'permissions','8'),(bot,'username','TD'),(channel,'guild_id','9'*18),(channel,'permission_overwrites',rules[:-1]),(rules[0],'deny','0')]:
    old=obj[key]
    obj[key]=value
    try: client.publish(sample)
    except ValueError: pass
    else: raise AssertionError('should block')
    obj[key]=old
assert len(writes)==1
`);
});
