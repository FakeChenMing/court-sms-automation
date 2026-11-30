ObjC.import('Foundation');
// Receipts created here have the same case/day marker as subsequent PDF receipts.
// SMS source lines live outside the PDF writer's managed notes block.
function run(argv) {
    const request=JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(argv[0],$.NSUTF8StringEncoding,null)));
    const p=request.event, verify=request.mode==='verify';
    if(!verify && request.mode!=='apply') throw Error('未知短信日程操作');
    const kind=p.kind, start=new Date(p.start), end=new Date(p.end), allDay=p.all_day===undefined ? kind!=='appointment' : p.all_day;
    const compact=s=>(s||'').replace(/\s/g,'').replace(/\(/g,'（').replace(/\)/g,'）');
    const exact=(s, line)=>(s||'').split(/\r?\n/).includes(line);
    if(!['receipt','boundary','appointment'].includes(kind) || !/^（20\d\d）.+号$/.test(p.case_number)
       || !Number.isInteger(p.source_rowid) || p.source_rowid<1 || !/^[a-f0-9]{64}$/.test(p.source_sha256)
       || !p.event_key.startsWith(p.case_number+'|') || !p.source_line.startsWith('法院短信来源：')
       || !p.source_line.includes('信息记录 '+p.source_rowid+'）') || !p.title.includes(p.case_number)
       || !/\+08:00$/.test(p.start) || !/^\d{4}-\d\d-\d\d$/.test(p.date) || !p.start.startsWith(p.date)
       || typeof allDay!=='boolean' || (kind==='receipt'&&!allDay) || (kind==='appointment'&&allDay)
       || (kind==='boundary'&&!allDay&&end-start!==60000)
       || !(end>start) || (allDay&&(!p.start.includes('T00:00:00')||end-start!==86400000))
       || (kind==='receipt'&&p.event_key!==p.case_number+'|收到材料|'+p.date)
       || /https?:\/\/|验证码|提取码|查询码|密码|庭审码/.test(p.source_line)) throw Error('短信日程缺少有效的原信、日期或事项依据');
    const app=Application('com.apple.iCal'),cal=app.calendars.byName(request.calendar_name||'法院工作日历');
    if(!cal.exists()) throw Error('工作日历不存在');
    const doc='法院材料事项ID：'+p.event_key, sms='法院短信事项ID：'+p.event_key;
    const lineKind='法院短信事项：'+kind+'｜'+p.action;
    // Distinct obligations can share an action verb and even a date.
    const sourceQuote=k=>compact(k.slice(k.indexOf('）。')+2)).replace(/[。；，,\s]/g,'');
    const proof=sourceQuote(p.source_line);
    const feeType=s=>{const m=s.match(/鉴定费|上诉费|保全费|受理费|诉讼费/);return m&&m[0]};
    const dateStart=new Date(p.date+'T00:00:00+08:00');
    function rows(){
        return cal.events.whose({startDate:{_greaterThan:new Date(dateStart.valueOf()-1),_lessThan:new Date(dateStart.valueOf()+86400000)}})().map(e=>({e,v:e.properties()}));
    }
    function classify(row){
        const v=row.v, title=compact(v.summary),notes=v.description||'';
        if(!(title.includes(compact(p.case_number))||compact(notes).includes(compact(p.case_number))))return '';
        if(exact(notes,sms)||exact(notes,doc))return 'marker';
        if(kind==='boundary' && !allDay && !v.alldayEvent && v.startDate.valueOf()!==start.valueOf())return '';
        if(kind==='receipt' && /收到|收件/.test(title))return 'possible';
        if(kind!=='receipt' && !/收到|收件/.test(title)){
            const otherFee=feeType(title+notes),plannedFee=feeType(p.source_line);
            if(otherFee&&plannedFee&&otherFee!==plannedFee)return '';
            if(title.includes(compact(p.action)) ||
               (p.action==='缴费'&&/预交|预缴|诉讼费/.test(title)) ||
               (p.action==='提交异议'&&title.includes('异议')))return 'possible';
        }
        return '';
    }
    function matched(){
        return rows().filter(row=>classify(row)!=='');
    }
    function validatedTime(v){
        return Boolean(v.alldayEvent)===allDay && v.startDate.valueOf()===start.valueOf() &&
            [0,...(allDay?[1000]:[])].includes(end.valueOf()-v.endDate.valueOf());
    }
    const found=matched();
    if(found.length>1)throw Error('同案同日存在多个可能日程，保留原日程');
    if(p.expected_uid && (found.length!==1||found[0].v.uid!==p.expected_uid))throw Error('已有日程UID或日期发生变化，停止新建');
    let event, created=false;
    if(found.length){
        const row=found[0], previous=row.v;
        if(!validatedTime(previous))throw Error('同案相关日程使用不同起止时间，停止另建');
        if(kind==='appointment' && (previous.location||'')!==(p.location||'')) throw Error('同场活动地点有差异，停止另建');
        const notes=previous.description||'';
        if(!exact(notes,p.source_line)||!exact(notes,sms)){
            if(verify)throw Error('日历缺少逐条短信来源');
            if(classify(row)!=='marker'){
                const t=compact(previous.summary);
                const receiptEquivalent=kind==='receipt' && (t.includes(compact(p.caption))||
                    (p.caption.includes('签字确认')&&t.includes('签字确认'))||
                    (p.caption.includes('鉴定结果')&&t.includes('鉴定结果')));
                const actionEquivalent=kind!=='receipt' && t.includes(compact(p.action)) &&
                    proof.length>=6 && compact(t+notes).replace(/[。；，,\s]/g,'').includes(proof);
                if(!receiptEquivalent&&!actionEquivalent)throw Error('同案同日有可能对应的人工事项，无法唯一确认内容，停止另建');
            }
            if(cal.writable()!==true||row.e.attendees().length||row.e.recurrence())throw Error('邀请、重复事项或只读日历，保留原日程');
            const extra=[p.party_note,p.source_line,lineKind,sms].filter(line=>line&&!exact(notes,line));
            // The verified same-day group can later receive actual document PDFs.
            // Keep the SMS and human notes outside the document-managed block.
            if(kind==='receipt'&&!exact(notes,doc)){
                if(notes.includes('【法院材料自动登记】')||notes.includes('法院材料事项ID：'))
                    throw Error('原收件已有不同的文书登记标记，停止更改');
                extra.push('【法院材料自动登记】',doc,'【自动登记结束】');
            }
            const current=row.e.properties();
            if((current.description||'')!==notes||current.summary!==previous.summary||!validatedTime(current))throw Error('人工日程在核对中发生变化');
            row.e.description=notes+(notes&&extra.length?'\n\n':'')+extra.join('\n');
        }
        event=row.e;
    }else{
        if(verify||p.expected_uid)throw Error('目标日程缺失');
        if(kind==='appointment' && start<=new Date()) throw Error('已过活动日期，保留短信记录');
        if(cal.writable()!==true)throw Error('目标日历不可写');
        const notes=[p.party_note,p.source_line,'法院短信初始标题：'+p.title,lineKind,sms,'【法院材料自动登记】',doc,'【自动登记结束】'].filter(Boolean).join('\n');
        event=app.Event({summary:p.title,startDate:start,endDate:end,description:notes,alldayEvent:allDay,location:p.location||''});
        cal.events.push(event);
        created=true;
    }
    const uid=event.uid();
    function byUid(){
        const es=cal.events.whose({uid:uid})();
        if(es.length!==1)throw Error('日历UID无法唯一回读');
        return es[0];
    }
    let saved=byUid();
    let alarm=saved.displayAlarms.triggerInterval();
    if(kind==='boundary'&&!alarm.includes(-10080)){
        if(verify||cal.writable()!==true||saved.attendees().length||saved.recurrence())throw Error('七天提醒缺失或无法安全添加');
        saved.displayAlarms.push(app.DisplayAlarm({triggerInterval:-10080}));
    }
    saved=byUid();
    const current=saved.properties(),after=matched(),actualAlarms=saved.displayAlarms.triggerInterval();
    if(after.length!==1||after[0].v.uid!==uid||!validatedTime(current)||
       !exact(current.description,p.source_line)||!exact(current.description,sms)||
       (kind==='boundary'&&actualAlarms.filter(x=>x===-10080).length!==1))
        throw Error('日历唯一性、时间、短信来源或提醒回读失败');
    return JSON.stringify({verified:true,uid:uid,match_count:1,event_key:p.event_key,title:current.summary,
        date:p.date,source_rowid:p.source_rowid,source_sha256:p.source_sha256,all_day:allDay,
        start_utc:current.startDate.toISOString(),end_utc:current.endDate.toISOString(),alarm_minutes:actualAlarms,
        created:created,verified_at:new Date().toISOString()});
}
