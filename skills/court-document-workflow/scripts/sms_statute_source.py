"""Read public statute records from the configured LawMCP stdio service."""
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
from legal_sources import tomllib

def chinese_number(n):
    digits='零一二三四五六七八九'; out=''; zero=False
    for power,unit in ((1000,'千'),(100,'百'),(10,'十'),(1,'')):
        d,n=divmod(n,power)
        if d:
            if zero:out+='零'
            if d!=1 or unit!='十' or out:out+=digits[d]
            out+=unit;zero=False
        elif out and n:zero=True
    return out

def statute_article(title, number):
    config=tomllib.loads((Path(os.environ.get('COURT_CODEX_CONFIG',str(Path.home()/'.codex/config.toml')))).read_text())['mcp_servers']['lawmcp']
    proc=subprocess.Popen([config['command'],*config.get('args',[])],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,env={**os.environ,**config.get('env',{})},bufsize=0)
    request_id=0
    def write(message):
        data=(json.dumps({'jsonrpc':'2.0',**message})+'\n').encode()
        proc.stdin.write(data);proc.stdin.flush()
    reader=os.fdopen(os.dup(proc.stdout.fileno()),'rb',buffering=0)
    buffer=bytearray()
    def rpc(method,params):
        nonlocal request_id
        request_id+=1;write(dict(id=request_id,method=method,params=params))
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            if b'\n' not in buffer:
                if not select.select([reader],[],[],max(0,deadline-time.monotonic()))[0]:break
                packet=reader.read(65536)
                if not packet:break
                buffer.extend(packet)
            if b'\n' in buffer:
                raw,_,rest=buffer.partition(b'\n');buffer[:]=rest
                response=json.loads(raw)
                if response.get('id')!=request_id:continue
                if 'error' in response:raise ValueError('LawMCP 公共法规查询返回错误')
                return response['result']
        raise ValueError('LawMCP 公共法规查询超时或连接中断')
    def call(name,args):
        result=rpc('tools/call',dict(name=name,arguments=args))
        if result.get('isError'):raise ValueError('LawMCP 国家库未返回法规正文')
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])
    try:
        rpc('initialize',dict(protocolVersion='2025-03-26',capabilities={},clientInfo=dict(name='court-sms-law-audit',version='1')))
        write(dict(method='notifications/initialized'))
        hits=call('search_flk_laws',dict(keyword=title,field='标题',matchMode='精确',validityStatuses=['有效'],limit=3))
        hits=[r for r in hits.get('items',[]) if r.get('title')==title and r.get('validityStatus')=='有效']
        if len(hits)!=1:raise ValueError('国家法律法规数据库未唯一定位现行有效版本')
        hit=hits[0];index,*extra=number.split('.')
        label='第'+chinese_number(int(index))+'条'+('之'+chinese_number(int(extra[0])) if extra else '')
        def section(offset):
            return call('get_flk_law_detail',dict(id=hit['id'],view='sections',sectionOffset=offset,sectionLimit=50))
        start=max(0,int(index)-5)
        detail=section(start)
        total=detail['totalSections']
        found=next((r for r in detail['sections'] if r.get('articleNumber')==label),None)
        if not found:
            for offset in range(0,total,50):
                rows=section(offset)['sections']
                found=next((r for r in rows if r.get('articleNumber')==label),None)
                if found:break
        if not found:raise ValueError('国家法律法规数据库未定位所引条号')
        enacted=detail.get('effectiveDate')
        if not enacted:
            tail=''.join(x.get('text','') for x in section(max(0,total-12)).get('sections',[]))
            date=re.search(r'本(?:法|条例|办法|规定|解释|规则)自(20\d{2}|19\d{2})年(\d{1,2})月(\d{1,2})日起施行',tail)
            if date:enacted='-'.join(f'{int(x):02d}' for x in date.groups())
        return dict(regulation_name=title,number=number,article_number=label,effective_date=enacted,
                    validity_status=hit['validityStatus'],content=found['text'],article_id=hit['id'],
                    issuing_authority=hit.get('issuingAuthority'),publication_date=hit.get('publicationDate'))
    finally:
        reader.close();proc.stdin.close()
        try:proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:proc.wait(timeout=2)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
        proc.stdout.close()
