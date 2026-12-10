#!/usr/bin/env python3
"""Client bridge Railway untuk otak Muse. Token dibaca dari file config mode 600."""
import json, os, sys, time, urllib.request
from pathlib import Path
cfg={}
for line in (Path.home()/'.config/muse-telegram/bridge.env').read_text().splitlines():
    if '=' in line: k,v=line.split('=',1); cfg[k]=v
BASE=cfg['BRIDGE_URL'].rstrip('/'); TOK=cfg['BRIDGE_TOKEN']
def call(method,path,data=None,raw=None,ctype='application/json'):
    body=raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    req=urllib.request.Request(BASE+path,data=body,method=method,headers={'Authorization':f'Bearer {TOK}','Content-Type':ctype})
    with urllib.request.urlopen(req,timeout=60) as r: return json.loads(r.read() or b'{}')
cmd=sys.argv[1]
if cmd=='queue': print(json.dumps(call('GET','/queue')))
elif cmd=='begin-episode': print(json.dumps(call('POST','/episode/begin',{'limit':int(sys.argv[2]) if len(sys.argv)>2 else 5})))
elif cmd=='context': print(json.dumps(call('GET',f'/episode/context?token={sys.argv[2]}&job_id={sys.argv[3]}')))
elif cmd=='commit': print(json.dumps(call('POST','/episode/commit',{'episode_token':sys.argv[2],'decision':json.loads(sys.stdin.read())})))
elif cmd=='fail-episode': print(json.dumps(call('POST','/episode/fail',{'episode_token':sys.argv[2],'reason':sys.argv[3]})))
elif cmd=='notify-owner': print(json.dumps(call('POST','/notify-owner',{'text':sys.argv[2]})))
elif cmd=='dialog-scan': print(json.dumps(call('GET','/dialog-scan')))
elif cmd=='scan-dialogs':
    print(json.dumps(call('POST','/dialog-scan/request',{})))
    deadline=time.time()+(int(sys.argv[2]) if len(sys.argv)>2 else 90)
    while time.time()<deadline:
        time.sleep(3); scan=call('GET','/dialog-scan')
        if scan.get('status')!='pending': print(json.dumps(scan)); break
    else: print(json.dumps({'status':'timeout'}))
elif cmd=='history':
    print(json.dumps(call('POST','/history/request',{'peer_id':int(sys.argv[2]),'limit':int(sys.argv[3]) if len(sys.argv)>3 else 50})))
    deadline=time.time()+90
    while time.time()<deadline:
        time.sleep(3); hist=call('GET','/history')
        if hist.get('status')!='pending': print(json.dumps(hist,ensure_ascii=False)); break
    else: print(json.dumps({'status':'timeout'}))
elif cmd=='upload-file':
    p=Path(sys.argv[2]); print(json.dumps(call('POST',f'/upload-file?filename={p.name}',raw=p.read_bytes(),ctype='application/octet-stream')))
else: raise SystemExit(f'unknown {cmd}')
