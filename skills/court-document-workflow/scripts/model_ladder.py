"""Bounded provider failover; no Calendar access and no credential handling."""
import json, os, re, subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone
TZ=timezone(timedelta(hours=8))
from sms_model_guard import SMS_TIERS as TIERS

SAFE_CODE=re.compile(r'MODEL_AGY_[A-Z_]+|MODEL_HTTP_\d{3}|MODEL_GPT_(?:AUTH|QUOTA|RATE_LIMIT|TIMEOUT|BAD_RESPONSE|CONFIG|RUNTIME|TRANSPORT)')

def public_tier(t):return {k:t[k] for k in ('service','model','reasoning_effort')}

def safe_diagnostic(stderr,tier,code):
 allowed={'insufficient_balance','quota_exceeded','authentication_rejected','permission_denied','rate_limited','quota_or_billing_unconfirmed','invalid_request','provider_server_error','unclassified','request_timeout','runtime_unavailable','configuration_rejected','invalid_response','transport_unavailable','native_tool_blocked'}
 for line in stderr.splitlines():
  if not line.startswith('MODEL_DIAGNOSTIC '):continue
  try:d=json.loads(line[len('MODEL_DIAGNOSTIC '):])
  except (TypeError,ValueError):continue
  if not isinstance(d,dict) or d.get('service')!=tier['service'] or d.get('model')!=tier['model'] or d.get('code')!=code:continue
  reason=d.get('reason')
  if reason not in allowed:continue
  if reason=='insufficient_balance' and code!='MODEL_HTTP_402':continue
  out={'reason':reason}
  if d.get('configuration_stage') in ('cli_version_gate','cli_contract_probe'):
   out['configuration_stage']=d['configuration_stage']
  return out
 return {}

def normalize_request(request):
 # Provider-specific thinking signatures must not be replayed to another provider.
 clean=json.loads(json.dumps(request))
 for message in clean.get('messages',[]):
  if isinstance(message.get('content'),list):
   message['content']=[b for b in message['content'] if b.get('type') not in ('thinking','redacted_thinking')]
 return clean

def valid_response(result):
 if not isinstance(result,dict) or result.get('type')!='message' or not isinstance(result.get('content'),list) or not result['content']:return False
 if result.get('stop_reason')=='max_tokens':return False
 blocks=result['content'];calls=[b for b in blocks if b.get('type')=='tool_use']
 if calls:return all(isinstance(c.get('id'),str) and isinstance(c.get('name'),str) and isinstance(c.get('input'),dict) for c in calls)
 text='\n'.join(b.get('text','') for b in blocks if b.get('type')=='text').strip()
 matches=re.findall(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```',text)
 if len(matches)==1:text=matches[0]
 try:return isinstance(json.loads(text),dict)
 except (TypeError,ValueError):return False

def invoke(request,state_dir,here,run_bridge,atomic,bypass=False,tiers=TIERS):
 path=state_dir/'model_ladder_health.json'
 try:health=json.loads(path.read_text())
 except FileNotFoundError:health={}
 # Health file is updated under a short lock only; never lock across a model call.
 import fcntl
 def save(attempts,selected=None):
  with (state_dir/'model_ladder_health.lock').open('a+') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   try:current=json.loads(path.read_text())
   except FileNotFoundError:current={}
   providers=current.get('providers',{})
   for a in attempts:
    if a['status']!='cooldown':providers[a['service']]=a
   atomic(path,{'checked_at':datetime.now(TZ).isoformat(),'providers':providers,'last_attempts':attempts,'selected':selected})
   aggregate={'service':'model-ladder','available':selected is not None,'checked_at':datetime.now(TZ).isoformat(),'attempts':attempts}
   if selected:aggregate.update(selected)
   else:aggregate.update(service='model-ladder',retry_at=(datetime.now(TZ)+timedelta(minutes=5)).isoformat())
   atomic(state_dir/'model_service.json',aggregate)
 attempts=[]
 for tier in tiers:
  now=datetime.now(TZ);identity=public_tier(tier);attempt=dict(identity,checked_at=now.isoformat())
  if tier.get('blocked'):
   attempts.append(dict(attempt,status='not_enabled',reason=tier['blocked']));continue
  prior=health.get('providers',{}).get(tier['service'],{})
  if not bypass and prior.get('model')==tier['model'] and prior.get('retry_at','')>now.isoformat():
   attempts.append(dict(attempt,status='cooldown',code=prior.get('code'),retry_at=prior['retry_at']));continue
  env=os.environ.copy()
  for name in ('ELECTRON_RUN_AS_NODE','NODE_OPTIONS','NODE_PATH'):env.pop(name,None)
  command=[os.environ.get('COURT_MODEL_NODE',str(Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node')),str(here/tier['bridge'])]
  payload=normalize_request(request);payload['output_config']={'effort':tier['reasoning_effort']}
  diagnostic={}
  try:
   response=run_bridge(command,input=json.dumps(payload,ensure_ascii=False),capture_output=True,text=True,timeout=1860,env=env)
   if response.returncode:
    match=SAFE_CODE.search(response.stderr or '');code=match.group() if match else 'MODEL_UNAVAILABLE'
    diagnostic=safe_diagnostic(response.stderr or '',tier,code)
   else:
    try:result=json.loads(response.stdout)
    except (TypeError,ValueError):result=None
    if valid_response(result):
     attempt.update(status='success');attempts.append(attempt)
     result['runtime']={**result.get('runtime',{}),**identity,'fallback_attempts':attempts}
     save(attempts,identity);return result
    code='MODEL_INVALID_RESPONSE'
  except subprocess.TimeoutExpired:code='MODEL_TIMEOUT'
  except OSError:code='MODEL_RUNTIME'
  minutes=60 if code in ('MODEL_HTTP_401','MODEL_HTTP_402','MODEL_HTTP_403','MODEL_GPT_AUTH','MODEL_GPT_QUOTA','MODEL_GPT_CONFIG','MODEL_GPT_RUNTIME','MODEL_RUNTIME') else 5
  attempts.append(dict(attempt,**diagnostic,status='failed',code=code,retry_at=(now+timedelta(minutes=minutes)).isoformat()))
 save(attempts)
 raise RuntimeError('全部可用审查服务失败，保留待处理：'+'；'.join(a['service']+':'+a.get('code',a.get('reason',a['status'])) for a in attempts))
