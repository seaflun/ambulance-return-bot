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

test('消防日按台北八時切分，已恢復不列失敗，敏感欄位不傳送', () => {
  python(`
day=datetime(2026,12,18,8,tzinfo=TAIPEI)
def event(stamp,status):
 return dict(record_type='action_result',item_kind='出入',occurred_at=stamp,status=status,snapshot=dict(completion_key='key'),error='private')
events=[event('2026-12-17T08:00:00','failed'),event('2026-12-18T07:59:59','submitted'),event('2026-12-18T08:00:00','failed')]
task=dict(task=dict(case_id='private',task_id='secret',service_type='ems',case_date='2026/12/17',case_time='2359',return_time='0030',patient_summary='patient'),
 site_statuses={'vehicle_mileage':{'status':'vehicle_mileage_saved'}},site_attempts={'vehicle_mileage':[{'status':'vehicle_mileage_failed'},{'status':'vehicle_mileage_saved'}]})
sections=operations(day,dict(events=events),[task,task],0)
text=str(sections)
assert '出入 1' in text and '救護 1 件' in text and '車輛里程' in text and '恢復' in text,text
assert not any(x in text for x in ('private','secret','patient'))
`);
});


test('超勤跨日比對假別與時數，首次建檔、失敗、跨月均不誤報', () => {
  python(`
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='8',personId='hidden',audit=review_alerts(['休息缺2h'],18),top=['○']*31,lower=['']*31,gaps={'3':2},details={'3':[['公假','08-10',2,'private']]})
def sample():
 return dict(queried=end.replace(hour=2).isoformat(),people=[p])
first,base=overtime(end,'115-12',sample(),None)
assert '首次' in str(first) and '08 王小明' in str(first)
end+=timedelta(days=1)
stale,keep=overtime(end,'115-12',None,base)
assert keep==base and len(stale)==1 and '失敗' in str(stale) and '王小明' not in str(stale)
p.update(audit={},gaps={},stats={'18':[[1,1]]},details={'3':[['補休','08-10',2,'private']]})
p['top'][24]='休2'
p['top'][17]='停2'
rows,new=overtime(end,'115-12',sample(),keep)
msg=str(rows)
assert '公假' in msg and '補休' in msg and '解除' in msg and '停2' in msg and '休2' not in msg and '超勤時數' not in msg,msg
assert 'hidden' not in msg and 'private' not in msg
assert '首次' in str(overtime(end,'115-12',sample(),dict(new,month='115-11'))[0])
`);
});

test('消防日報跨重啟補發、續頁、避免重送，超時未確認不盲送', () => {
  python(`
db=sqlite3.connect(':memory:')
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
class Fake:
 channel="/channels/1"
 def daily_channel(self): return self
 cfg={'channel':'1','app':'2'}
 def check(self):return False
 def api(self,path,body):
  assert body['allowed_mentions']=={'parse':[]} and len(body['content'])<=2000
  writes.append(body['nonce'])
  if len(writes)==2:raise OSError()
  return dict(id='3',channel_id='1',author=dict(id='2'))
writes=[]
def build(root,day,base):
 return [('測試',['字'*500]*6)],{}
f=Fake()
daily_tick(db,f,None,end-timedelta(seconds=1),build)
assert not writes
try: daily_tick(db,f,None,end+timedelta(minutes=1),build)
except OSError:pass
assert len(writes)==2
daily_tick(db,f,None,end+timedelta(seconds=121),build)
assert len(writes)==3 and writes[1]==writes[2]
daily_tick(db,f,None,end+timedelta(hours=1),build)
assert len(writes)==3
writes.clear()
try:daily_tick(db,f,None,end+timedelta(days=1),build)
except OSError:pass
assert daily_tick(db,f,None,end+timedelta(days=1,minutes=10),build)=='delivery_unconfirmed'
assert len(writes)==2
`);
});

test('消防日報只能使用唯一且通過驗證的私人頻道', () => {
  python(`
cfg=dict(app='1'*18,owner='2'*18,channel='3'*18,guild='4'*18,token='synthetic')
client=Discord(cfg)
channel=dict(type=0,id='6'*18,name='消防日報',guild_id=cfg['guild'],permission_overwrites=[])
for channels in ([],[channel,channel],[dict(channel,id=cfg['channel'])]):
 client.api=lambda path:channels
 try: client.daily_channel()
 except ValueError: pass
 else: raise AssertionError('destination')
client.api=lambda path:[channel]
target=client.daily_channel()
target.api=lambda path:dict(id=cfg['app'],bot=True,username='SinpoSmart') if path.endswith('@me') else channel
try: target.check()
except ValueError as e: assert str(e)=='permissions'
else: raise AssertionError('permissions')
`);
});

test('跨年只比對同月份，假表符號保留，漏查當日不解除，異常持續按日計算', () => {
  python(`
end=datetime(2027,1,1,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='8',top=['消']*31,lower=['']*31,pending=[31],audit=review_alerts(['停休用途待查'],31))
def query():
 return dict(queried=end.replace(hour=2).isoformat(),people=[p])
_,base=overtime(end,'115-12',query(),None)
end+=timedelta(days=1)
p['top'][30]='❤'
rows,b=overtime(end,'115-12',query(),base)
assert '消 → ❤' in str(rows) and '持續 2 天' in str(rows),rows
rows,c=overtime(end,'115-12',dict(query(),queried='2027-01-01T02:00:00'),b)
assert b==c and len(rows)==1 and '失敗' in str(rows) and '王小明' not in str(rows)
`);
});

test('待幹部補登獨立列出，部分補回不誤報解除，結清才解除', () => {
  python(`
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='23',top=['○']*31,lower=['']*31)
base=None
for paid in (0,1,2):
    msg=f'17 日待幹部補登｜應補回 2 小時、已補回 {paid} 小時、尚欠 {2-paid} 小時'
    p['audit']=review_alerts([msg] if paid<2 else [],18,[])
    lines,base=overtime(end,'115-12',dict(queried=end.replace(hour=2).isoformat(),people=[p]),base)
    text=' '.join(lines)
    assert '確定異常｜無' in text and '待確認｜無' in text,text
    if paid<2:
        assert '待幹部補登 23' in text and f'已補回 {paid} 小時' in text and '待幹部補登' not in text.split('已解除')[-1],text
    else:
        assert '待幹部補登' in text.split('已解除')[-1],text
    end+=timedelta(days=1)
assert 'private' not in str(review_alerts([msg+'private'],18,[]))
`);
});

test('網頁核對優先於原始缺口，合併同類待確認，未來衝突僅預警，不外傳備註', () => {
  python(`
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='22',top=['○']*31,lower=['']*31,gaps={'3':2},notices={'3':[{'state':'查無通報'}]})
p['audit']=review_alerts(['29 日內勤連休不可夾月輪休','公假通報待確認','公假待補','private','21 日內勤差勤假別待查','22 日內勤差勤假別待查'],18)
sample=dict(queried=end.replace(hour=2).isoformat(),people=[p])
lines,base=overtime(end,'115-12',sample,None)
text=' '.join(lines)
assert '缺口' not in text and 'private' not in text and '查無通報' not in text,text
assert text.count('公假通報待確認')==1 and '12/21、22' in text and '未來預警' in text and '確定異常｜無' in text,text
p['audit']=review_alerts(['17 日輪休誤登休息'],19)
end+=timedelta(days=1)
sample['queried']=end.replace(hour=2).isoformat()
lines,base=overtime(end,'115-12',sample,base)
assert '已解除' in str(lines) and '12/17 輪休誤登休息' in str(lines)
`);
});

test('網頁規則需與私人核對副本完整相同，缺少人員不刊登舊名單',()=>{
  python(`
import tempfile
with tempfile.TemporaryDirectory() as folder:
 root=Path(folder)
 for name in RULE_FILES:
  path=root/name
  path.parent.mkdir(exist_ok=True,parents=True)
  path.write_bytes(name.encode())
 private=root/'private'
 rules=private/rules_key(root)
 rules.mkdir(parents=True)
 for name in RULE_FILES:
  path=rules/name
  path.parent.mkdir(exist_ok=True,parents=True)
  path.write_bytes(name.encode())
 assert review_rules(root,private)==rules
 (rules/RULE_FILES[0]).write_bytes(b'changed')
 try: review_rules(root,private)
 except ValueError: pass
 else: raise AssertionError("mismatch accepted")
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='22',top=['○']*31,lower=['']*31,audit=review_alerts(['來源待核'],18))
sample=dict(queried=end.replace(hour=2).isoformat(),people=[p,dict(p,name='陳小明',number='23')])
_,b=overtime(end,'115-12',sample,None)
rows,_=overtime(end,'115-12',dict(sample,people=[p]),b)
assert '陳小明' not in str(rows) and '沿用' not in str(rows)
alerts=report_alerts(dict(issues=['來源待核','12 日班表來源差異'],errors=['12 日班表來源差異'],later=['休息時數']),18)
assert '待確認|來源待核' in alerts.values()
assert '未來預警|休息時數' in alerts.values()
assert any(v.startswith('確定異常|') for v in alerts.values())
`);
});
test('核對失敗不得刊登舊異常，首次換版不把舊規則誤報列為解除，保留網頁工時上限', () => {
  python(`
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
p=dict(name='王小明',number='22',top=['○']*31,lower=['']*31,audit=review_alerts(['超勤超出上限 2 小時'],18))
sample=dict(queried=end.replace(hour=2).isoformat(),people=[p])
rows,b=overtime(end,'115-12',sample,{'month':'115-12','people':{'bad':{}}})
assert '首次' in str(rows) and '超勤超出上限 2 小時' in str(rows)
rows,keep=overtime(end,'115-12',None,b)
assert b==keep and '王小明' not in str(rows) and '上限' not in str(rows)
`);
});

test('消防日報依案件列出多車及返隊時間，保留個別失敗、人工、恢復，跨日排序', () => {
  python(`
end=datetime(2026,12,18,8,tzinfo=TAIPEI)
def task(case,tid,vehicle,clock,back,state):
 return dict(task=dict(case_id=case,task_id=tid,vehicle=vehicle,case_time=clock,case_date='2026/12/18' if clock=='0131' else '2026/12/17',service_type='ems',return_time=back),site_statuses={'vehicle_mileage':{'status':state}})
a=task('secret','a','新坡95','0131','0224','vehicle_mileage_saved')
a['site_attempts']={'vehicle_mileage':[{'status':'vehicle_mileage_failed'}]}
b=task('secret','b','新坡92','0131','0408','vehicle_mileage_failed')
c=task('other','c','新坡92','2228','0004','completed_by_user')
d=task('secret','d','新坡12','1000','1100','vehicle_mileage_saved')
d['task'].update(service_type='disaster',vehicle_entries=[dict(vehicle='新坡12',return_time='1100'),dict(vehicle='新坡15',return_time='')])
e=task('third','e','private','0131','0450','vehicle_mileage_saved')
for item in (a,b):
 item['site_statuses'].update(duty_work_log={'status':'duty_work_log_saved'},fuel_record={'status':'not_started'},volunteer_assist={'status':'not_applicable'})
e['site_statuses']['fuel_record']={'status':'fuel_record_saved'}
result=operations(end,{},[a,b,a,c,d,e],0)
title,lines=result[1]
assert '救護 3 件' in title and len(lines)==3 and '22:28' in lines[0] and '人工' in lines[0],lines
both=next(line for line in lines if '02:24' in line)
assert '成功 1／2 站' in both and '成功 0／1 站' in lines[0],lines
assert any('成功 2／2 站' in line for line in lines)
assert '成功 1／1 站' in result[2][1][0]
assert '新坡95' in both and '新坡92' in both and '04:08' in both and '失敗' in both and '恢復' in both,both
assert '未返隊 1 件' in result[2][0] and '新坡15 未返隊' in result[2][1][0]
assert 'private' not in str(result) and 'secret' not in str(result)
`);
});
