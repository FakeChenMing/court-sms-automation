const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const script=fs.readFileSync(path.join(__dirname,'../scripts/runtime/sms_notice_calendar.js'),'utf8');
let request,events=[],seq=0;
function model(p){
    const entry={...p,uid:String(++seq)},alarms=[];
    return {properties:()=>({...entry}),uid:()=>entry.uid,attendees:()=>[],recurrence:()=>null,
        get description(){return entry.description},set description(v){entry.description=v},
        displayAlarms:{triggerInterval:()=>[...alarms],push:a=>alarms.push(a.triggerInterval)}};
}
const feed={push:x=>events.push(x),whose:q=>()=>events.filter(x=>{
    const v=x.properties();
    return q.uid?v.uid===q.uid:v.startDate>q.startDate._greaterThan&&v.startDate<q.startDate._lessThan;
})};
const app={calendars:{byName:()=>({events:feed,exists:()=>true,writable:()=>true})},Event:model,DisplayAlarm:x=>x};
const ctx={Date,JSON,Application:()=>app,ObjC:{import(){},unwrap:x=>x},$:{NSString:{stringWithContentsOfFileEncodingError:()=>JSON.stringify(request)}}};
vm.runInNewContext(script,ctx);
const ca='（2026）测0101民终77号',day='2026-05-15',hash='a'.repeat(64);
function plan(id,kind,caption,date=day){
    let start=new Date(date+'T00:00:00+08:00'),end=new Date(start.valueOf()+86400000);
    return {event_key:ca+(kind==='receipt'?'|收到材料|':'|短信事项|')+date,kind,date,case_number:ca,
        start:date+'T00:00:00+08:00',end:new Date(end.valueOf()+8*3600e3).toISOString().slice(0,19)+'+08:00',
        source_rowid:id,source_sha256:hash,source_line:'法院短信来源：测试（信息记录 '+id+'）。'+caption+'。',
        title:ca+'｜'+caption,caption,action:kind==='receipt'?'收到材料':'提交异议',location:''};
}
function call(event,mode='apply'){request={mode,event};return JSON.parse(ctx.run(['plan']));}
const p=plan(12,'receipt','收到法院文书签字确认通知');
const first=call(p);assert.equal(first.created,true);assert.equal(call(p).uid,first.uid);
assert.equal(call({...p,expected_uid:first.uid},'verify').uid,first.uid);
assert.equal(call(plan(13,'receipt','收到法院鉴定结果通知')).uid,first.uid);
assert.equal(events.length,1);assert(events[0].description.includes('信息记录 12'));assert(events[0].description.includes('信息记录 13'));
const d=plan(13,'boundary','对鉴定结果有异议时提交异议','2026-06-02');
assert.equal(call(d).alarm_minutes[0],-10080);assert.equal(call(d).alarm_minutes.length,1);
assert.equal(call(d,'verify').match_count,1);
const variant={...d,event_key:d.event_key+'|another-clause',source_rowid:16,
    source_line:'法院短信来源：测试（信息记录 16）。如对另一报告有异议，请在2026-06-02前提交异议。'};
assert.throws(()=>call(variant),/无法唯一/);assert.equal(events.length,2);
const before=events[0].description;
assert.throws(()=>call({...p,expected_uid:'moved'}),/UID/);assert.equal(events[0].description,before);
events=[model({summary:ca+'｜收到工资文件',description:'人工备注',startDate:new Date(p.start),endDate:new Date(p.end),alldayEvent:true})];
assert.throws(()=>call(p),/无法唯一/);assert.equal(events.length,1);assert.equal(events[0].description,'人工备注');
events=[model({summary:'人工 '+p.title,description:'律师原备注',startDate:new Date(p.start),endDate:new Date(p.end),alldayEvent:true})];
assert.equal(call(p).created,false);assert.equal(events[0].properties().summary,'人工 '+p.title);assert(events[0].description.startsWith('律师原备注'));
assert.throws(()=>call({...p,source_line:p.source_line+' https://example.invalid'}),/依据/);
console.log('短信日历创建、两次回读、同日合并、七天提醒、人工内容及冲突保留通过');
events=[];
const cutoff={...d, all_day:false,start:d.date+'T17:05:00+08:00',end:d.date+'T17:06:00+08:00'};
const cutoffUID=call(cutoff).uid;
assert.equal(call(cutoff,'verify').uid,cutoffUID);
assert.equal(call(cutoff,'verify').all_day,false);
assert.deepEqual([...call(cutoff,'verify').alarm_minutes],[-10080]);
const later={...cutoff,event_key:d.event_key+'-later',start:d.date+'T18:05:00+08:00',end:d.date+'T18:06:00+08:00'};
assert.notEqual(call(later).uid,cutoffUID);
assert.equal(call(cutoff,'verify').match_count,1);
assert.throws(()=>call({...cutoff,end:d.date+'T18:00:00+08:00'}),/依据/);
