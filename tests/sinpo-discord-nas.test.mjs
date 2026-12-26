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

test('里程倒退通知僅包含異常車號、落差和紀錄編號，保留去重及原按鈕', () => {
  const result = JSON.parse(python(`
stamp='2026-10-24T14:02:03'
text='登入帳號：private。PPE 里程倒退 890 公里（紀錄 42）。2026/10/24 09:05 結束 8744 公里，2026/10/24 09:55 結束 7854 公里。@everyone'
site=dict(status='vehicle_mileage_failed',updated_at=stamp,detail=text,exception_type='mileage_sequence')
task={'task':{'task_id':'hidden','vehicle':'新坡91'}, 'site_statuses':{'vehicle_mileage':site}}
event=next(task_errors(task))
db=sqlite3.connect(':memory:')
start=initialize(db,event['at'])
ingest(db,[event,event],start,start)
sent=[]
deliver(db,lambda row: sent.append(render(row)) or '5'*18)
assert len(sent)==1 and pending(db)==0
site['vehicle_results']={'新坡91':dict(status='vehicle_mileage_saved',detail=text),
                         '新坡95':dict(status='vehicle_mileage_failed',detail=text)}
multi=next(task_errors(task))
site['vehicle_results']={'敏感資料@everyone':dict(status='vehicle_mileage_failed',detail=text)}
invalid=next(task_errors(task))
print(json.dumps([event,sent[0],render(multi),render(invalid),invalid],ensure_ascii=False))
`));
  const [event, single, multi, invalid] = result;
  assert.equal(event.issue, 'verify');
  assert.match(single.embeds[0].description, /新坡91.*PPE 里程倒退 890 公里.*紀錄 42/);
  assert.match(multi.embeds[0].description, /新坡95.*PPE 里程倒退 890 公里/);
  assert.doesNotMatch(JSON.stringify([multi, invalid]), /新坡91/);
  assert.match(single.embeds[0].description, /只重試/);
  assert.equal(single.content.split('\n').length, 3);
  assert.match(single.components[0].components[0].custom_id, /^nas1:[a-f0-9]{24}:worker:vehicle_mileage:verify:1:/);
  assert.deepEqual(single.allowed_mentions, { parse: [] });
  assert.doesNotMatch(JSON.stringify(result), /private|hidden|@everyone|敏感資料|09:05|8744|7854/);
});

test('距離不符、未銜接和單趟超限用固定文案，不轉傳原文或私人車牌', () => {
  python(`
for issue in ('行駛距離不符，相差 949', '里程未銜接 5', '單趟行駛 311', '後一筆預計行駛 310'):
    brief=f'PPE {issue} 公里（紀錄 42）。'
    site=dict(status='vehicle_mileage_failed',updated_at='2026-10-24T14:02:03',detail=brief+'不應轉傳')
    task={'task':{'task_id':'sample','vehicle':'ABC-1234'},'site_statuses':{'vehicle_mileage':site}}
    event=next(task_errors(task))
    assert event['issue']=='verify'
    for cards in (True, False):
        msg=render(event,allow_embed=cards)
        content=msg['embeds'][0]['description'] if cards else msg['content']
        assert bool(msg.get('embeds'))==cards
        assert brief in content and 'ABC-1234' not in content and '不應轉傳' not in content
`);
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
sample['mileage_warnings']=['新坡95｜PPE 里程倒退 890 公里（紀錄 42）。']
client.publish(sample)
assert len(writes)==2 and 'embeds' not in writes[-1] and '新坡95' in writes[-1]['content']
roles[0]['permissions']=str(1024 | 0x4000)
client.publish(sample)
assert len(writes)==3 and '新坡95' in writes[-1]['embeds'][0]['description']
`);
});

test('明確帳密拒絕只通知，不建立 Codex 按鈕，模糊登入與核對仍分流', () => {
  const result = JSON.parse(python(`
stamp='2026-12-17T12:51:18'
def desktop(**changes):
    row=dict(event_id='private',record_type='login_failed',occurred_at=stamp)
    return next(day_errors({'events':[dict(row,**changes)]}))
def worker(**changes):
    row=dict(status='vehicle_mileage_failed',updated_at=stamp)
    return next(task_errors({'task':{'task_id':'hidden'},'site_statuses':{'vehicle_mileage':dict(row,**changes)}}))
blocked=[desktop(snapshot={'error_code':'invalid_credentials'}),
         desktop(snapshot={'login_diagnostic':{'reason_code':'invalid_credentials'}}),
         desktop(error='帳號或密碼錯誤，已停止登入。'),
         worker(error_code='oa_credentials_rejected'),
         worker(failure_reason='帳號密碼有誤'),worker(detail='Invalid credentials'),
         worker(detail='消防勤務自動登入失敗：帳密錯誤'),desktop(error='登入失敗：帳號或密碼錯誤')]
normal=[desktop(error='未確認是帳密錯誤'),desktop(error='登入失敗'),
        worker(failure_reason='帳號密碼欄位找不到元素'),
        worker(failure_reason='帳密錯誤',exception_type='mileage_sequence'),
        worker(failure_reason='驗證碼錯誤')]
print(json.dumps([[e['issue'] for e in blocked],[render(e) for e in blocked],[e['issue'] for e in normal]]))
`));
  assert.deepEqual(result[0], Array(8).fill('credentials'));
  for (const alert of result[1]) {
    assert.deepEqual(alert.components, []);
    assert.doesNotMatch(JSON.stringify(alert), /private|hidden|custom_id/);
  }
  assert.deepEqual(result[2], ['login','login','selector','verify','unknown']);
});
