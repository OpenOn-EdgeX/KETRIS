"""KPI2 GPU/MIG test entrypoint. Precheck is read-only and fails closed.

This tool never edits a queue, scheduler, driver mode or MIG geometry. Operators
prepare those external prerequisites before the corresponding solo/edge stage.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
import uuid

ROOT=Path(__file__).resolve().parents[1]
OWNER='ketris.re.kr/selfcheck-owner'
GPU='GPU-00000000-0000-0000-0000-000000000000'
VERSION='1.2.5-gpu-kpi2-20261125'


def atomic_json(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.tmp-'+str(os.getpid()))
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    tmp.replace(path)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def default_protocol():
    return dict(schema_version=1,protocol_id='ketris-kpi2-gpu-v1',node='<node name>',gpu_uuid=GPU,total_sm=188,
        namespace='edge-dev',queue_name='gpu-lq',solo_resource='keti.re.kr/lsu',solo_units=240,
        image='docker.io/library/kraken-npu:qwen',python='/usr/bin/python3.10',
        model_path='<model directory>',
        site_packages='<python site-packages directory>',
        dcgm_url='http://127.0.0.1:9400/metrics',start_timeout_s=180,progress_timeout_s=30,
        input_tokens=256,output_tokens=64,seed=1124,infer_slo_ms=30000,
        training_mode='lora',lora_rank=8,lora_alpha=16,lora_dropout=0,
        lora_target_modules=['q_proj','v_proj'],checkpoint_max_bytes=67108864,
        runtime_namespace='kube-system',runtime_daemonset='ketris-mig-runtime',
        scheduler_namespace='keti-exec-system',scheduler_deployment='keti-scheduler',
        reservation_evidence_url=None,
        scheduler_decisions_url='http://<scheduler address>/decisions',resource_pool_url='http://127.0.0.1:8082',
        inventory={'gpu_uuid':GPU,'total_sm':188,'migs':[]},
        assignments=[dict(id=f'train-{i+1}',role='train',partition=i,space_percent=50,time_weight=3) for i in range(3)]+
                    [dict(id=f'infer-{i+1}',role='infer',partition=i,space_percent=50 if i<3 else 100,time_weight=1) for i in range(4)])


def validate_protocol(p):
    if p.get('schema_version')!=1 or not p.get('protocol_id'):raise ValueError('unsupported protocol')
    if p.get('gpu_uuid')!=p.get('inventory',{}).get('gpu_uuid'):raise ValueError('GPU identity mismatch')
    if p.get('total_sm')!=188:raise ValueError('this protocol requires physical 188 SM')
    aa=p.get('assignments',[])
    if len(aa)!=7 or len({a.get('id') for a in aa})!=7:raise ValueError('seven unique workload IDs required')
    if sorted(a.get('role','') for a in aa)!=['infer']*4+['train']*3:raise ValueError('three training and four inference roles required')
    expected=[(0,'train',50,3),(1,'train',50,3),(2,'train',50,3),(0,'infer',50,1),(1,'infer',50,1),(2,'infer',50,1),(3,'infer',100,1)]
    actual=[(a.get('partition'),a.get('role'),a.get('space_percent'),a.get('time_weight')) for a in aa]
    if sorted(actual)!=sorted(expected):raise ValueError('approved fixed A-C train/infer, D infer plan differs')
    for k in ('input_tokens','output_tokens','start_timeout_s','progress_timeout_s','solo_units'):
        if type(p.get(k)) is not int or p[k]<=0:raise ValueError(k+' must be positive integer')
    for k in ('namespace','queue_name','image','node','model_path','site_packages'):
        if not isinstance(p.get(k),str) or not p[k]:raise ValueError(k+' is required')
    for k in ('model_path','site_packages'):
        if not Path(p[k]).is_absolute():raise ValueError(k+' must be absolute')
    if not math.isfinite(p.get('infer_slo_ms',float('nan'))) or p['infer_slo_ms']<=0:raise ValueError('invalid SLO')
    return p


def formal_window(warmup,duration,runs):return warmup==120 and duration==600 and runs==3


def is_owned(obj, owner, uid):
    m=obj.get('metadata',{})
    return m.get('uid')==uid and m.get('labels',{}).get(OWNER)==owner


def build_workload_manifest(p,a,owner,mode,output_host_dir):
    native=mode=='solo';migs=p['inventory']['migs']
    target=p['gpu_uuid'] if native else migs[a['partition']]['uuid']
    key=p['solo_resource'] if native else migs[a['partition']]['resource_name']
    units=p['solo_units'] if native else a['space_percent']
    name=(owner+'-'+a['id'])[:63]
    labels={OWNER:owner,'ketris.re.kr/selfcheck-workload':a['id'],'kueue.x-k8s.io/queue-name':p['queue_name'],
            'keti.re.kr/workload-id':name,'keti.re.kr/workload-kind':a['role']}
    ann={} if native else {'ketris.re.kr/mig-uuid':target,'ketris.re.kr/time-weight':str(a['time_weight'])}
    command=[p['python'],'-m','gpu_util.launch','--native' if native else '--ketris',a['role'],
        '--config','/evidence/'+a['id']+'/worker-config.json','--output','/evidence/'+a['id']]
    container=dict(name='workload',image=p['image'],imagePullPolicy='Never',command=command,
        env=[dict(name='PYTHONPATH',value='/selfcheck:/gpu-python'),dict(name='PYTHONUNBUFFERED',value='1'),
             dict(name='HF_HUB_OFFLINE',value='1'),dict(name='TRANSFORMERS_OFFLINE',value='1'),dict(name='TOKENIZERS_PARALLELISM',value='false')],
        resources={'requests':{'cpu':'250m','memory':'1Gi',key:units},'limits':{'memory':'6Gi',key:units}},
        ports=[dict(containerPort=8080,name='http')],
        volumeMounts=[dict(name='code',mountPath='/selfcheck',readOnly=True),dict(name='model',mountPath='/model',readOnly=True),
                      dict(name='python',mountPath='/gpu-python',readOnly=True),dict(name='evidence',mountPath='/evidence'),dict(name='shm',mountPath='/dev/shm')])
    container['env'] += [dict(name=key,value='1') for key in ('OMP_NUM_THREADS','MKL_NUM_THREADS','OPENBLAS_NUM_THREADS')]
    spec=dict(restartPolicy='Never' if a['role']=='train' else 'Always',runtimeClassName='nvidia',
        nodeSelector={'kubernetes.io/hostname':p['node']},automountServiceAccountToken=False,terminationGracePeriodSeconds=120,
        containers=[container],volumes=[dict(name='code',hostPath={'path':str(ROOT),'type':'Directory'}),
             dict(name='model',hostPath={'path':p['model_path'],'type':'Directory'}),
             dict(name='python',hostPath={'path':p['site_packages'],'type':'Directory'}),
             dict(name='evidence',hostPath={'path':output_host_dir,'type':'Directory'}),dict(name='shm',emptyDir={'medium':'Memory','sizeLimit':'512Mi'})])
    pod=dict(metadata=dict(labels=labels,annotations=ann),spec=spec)
    meta=dict(name=name,namespace=p['namespace'],labels=labels)
    if a['role']=='train':out=dict(apiVersion='batch/v1',kind='Job',metadata=meta,spec=dict(backoffLimit=0,template=pod))
    else:out=dict(apiVersion='apps/v1',kind='Deployment',metadata=meta,spec=dict(replicas=1,selector={'matchLabels':{OWNER:owner,'ketris.re.kr/selfcheck-workload':a['id']}},template=pod))
    return out


def assess_state(s,role,now_ns,restarts,timeout_s=30):
    reasons=[]
    if restarts:reasons.append('RESTART')
    if s.get('error_count',0):reasons.append('WORKER_ERROR')
    if not s.get('ready'):reasons.append('NOT_READY')
    if s.get('phase') in ('done','completed','failed','stopped','error'):reasons.append('WORKLOAD_DONE')
    progress=s.get('last_progress_monotonic_ns')
    if type(progress) is not int or not 0<=now_ns-progress<=timeout_s*1e9:reasons.append('PROGRESS_STALE')
    if (s.get('step',0) if role=='train' else s.get('completed_requests',0))<1:reasons.append('NO_PROGRESS')
    return {'ok':not reasons,'reasons':reasons}


def assess_fetched_state(s,role,restarts,timeout_s=30):
    return assess_state(s,role,time.monotonic_ns(),restarts,timeout_s)


def resolve_counters(rows,inventory,wall_time_ms=None):
    targets={m['uuid']:m for m in inventory['migs']};result={}
    for r in rows:
        if r['field_id'] not in (1001,1002):continue
        target=r.get('uuid')
        if target not in targets and r.get('gpu_uuid')==inventory['gpu_uuid']:
            gi=r.get('gpu_instance_id')
            matches=[m['uuid'] for m in targets.values() if str(m.get('gpu_instance_id'))==str(gi)] if gi is not None else []
            if len(matches)==1:target=matches[0]
            elif len(targets)==1 and inventory['gpu_uuid'] in targets and gi is None:target=inventory['gpu_uuid']
        if target not in targets:continue
        timestamp=r.get('timestamp_ms')
        wall=time.time()*1000 if wall_time_ms is None else wall_time_ms
        if timestamp is not None and not -1000<=wall-timestamp<=2500:
            raise ValueError('stale or future explicit profiling timestamp')
        metric='gr' if r['field_id']==1001 else 'sm'
        dest=result.setdefault(target,{})
        if metric in dest:raise ValueError('ambiguous duplicate metric for '+target)
        value=r['value']
        if not math.isfinite(value) or not 0<=value<=1:raise ValueError('unsupported or invalid profiling counter')
        dest[metric]=value
    return result


class Kube:
    def call(self,args,obj=None,timeout=15):
        c=['kubectl','--request-timeout=10s']+list(args)
        r=subprocess.run(c,input=None if obj is None else json.dumps(obj),capture_output=True,text=True,timeout=timeout)
        if r.returncode:raise RuntimeError(r.stderr.strip()[:900])
        return r.stdout
    def get(self,kind,name=None,namespace=None,extra=()):
        args=['get',kind]+([name] if name else [])+(['-n',namespace] if namespace else [])+list(extra)+['-o','json']
        return json.loads(self.call(args))


def http(url,body=None,timeout=2):
    data=None if body is None else json.dumps(body).encode()
    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/json'} if body is not None else {})
    with urllib.request.urlopen(req,timeout=timeout) as r:return r.read().decode()


def collect_counter_sample(p,stamp=None,fetch=http,clock=None):
    """Transport outages may be missing; corrupt counters always invalidate."""
    from .metrics import parse_prometheus
    clock=clock or time.monotonic_ns
    try:text=fetch(p['dcgm_url'],timeout=.8)
    except OSError as e:
        stamp=clock() if stamp is None else stamp
        return dict(monotonic_ns=stamp,transport_error=str(e)),dict(monotonic_ns=stamp,values={})
    stamp=clock() if stamp is None else stamp
    # ValueError intentionally propagates: stale/duplicate/invalid is not idle
    # or a tolerated missing observation, even if just one scrape is affected.
    try:values=resolve_counters(parse_prometheus(text),p['inventory'])
    except ValueError as error:
        error.raw_text=text
        raise
    return dict(monotonic_ns=stamp,text=text),dict(monotonic_ns=stamp,values=values)


def validate_released(receipts,expected_ids):
    ids=[x.get('workload_id') for x in receipts]
    if not expected_ids or set(ids)!=set(expected_ids) or len(ids)!=len(expected_ids) or any(x.get('state')!='RELEASED' for x in receipts):
        raise ValueError('original workload IDs not all RELEASED exactly once')


def read_catalog(kube,p):
    cm=kube.get('configmap','ketris-mig-inventory','kube-system')
    node=json.loads(cm['data']['catalog.json'])['nodes'][p['node']]
    ts=datetime.fromisoformat(node['observed_at'].replace('Z','+00:00'))
    if node.get('status')!='ok' or not -5<=(datetime.now(timezone.utc)-ts).total_seconds()<=15:raise ValueError('KETRIS catalog unavailable/stale')
    items=sorted((x for x in node.get('instances',[]) if x['gpu_uuid']==p['gpu_uuid']),key=lambda x:x['gi_id'])
    if len(items)!=4 or any(x.get('profile_sm')!=46 for x in items):raise ValueError('four live 46SM MIG instances required')
    return dict(gpu_uuid=p['gpu_uuid'],total_sm=188,migs=[dict(uuid=x['mig_uuid'],sm=x['profile_sm'],resource_name=x['resource_name'],gpu_instance_id=str(x['gi_id']),generation=x['generation']) for x in items])


def check_queue_resources(cq,required,mode):
    covered=set(k for g in cq['spec'].get('resourceGroups',[]) for k in g.get('coveredResources',[]))
    if mode=='edge' and not any(k.startswith('keti.re.kr/mig-') for k in covered):
        raise ValueError('existing ClusterQueue '+cq['metadata']['name']+' has no MIG-share quota; covered='+','.join(sorted(covered)))
    if None in required or not required:raise ValueError('current MIG resource keys absent')
    missing=set(required)-covered
    if missing:raise ValueError('MIG/GPU resources missing from existing ClusterQueue '+cq['metadata']['name']+': '+','.join(sorted(missing)))
    for key in required:
        minimum=required[key] if isinstance(required,dict) else 100
        quotas=[int(r.get('nominalQuota',0)) for g in cq['spec'].get('resourceGroups',[]) for f in g.get('flavors',[]) for r in f.get('resources',[]) if r.get('name')==key]
        if not quotas or max(quotas)<minimum:raise ValueError('usable nominal quota below '+str(minimum)+' for '+key)


def verify_image_cache(image,listing,manifest_text,check_text):
    """Validate live containerd target/content, independent of kubelet tag lists."""
    rows=[line.split() for line in listing.splitlines() if line.split() and line.split()[0]==image]
    if len(rows)!=1 or len(rows[0])<3:raise ValueError('exact cached image target not uniquely verified')
    expected=rows[0][2]
    actual='sha256:'+hashlib.sha256(manifest_text.encode()).hexdigest()
    if expected!=actual:raise ValueError('cached image manifest digest MISMATCH')
    manifest=json.loads(manifest_text)
    config_digest=manifest.get('config',{}).get('digest','')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',config_digest):raise ValueError('image config digest absent')
    checks=[line for line in check_text.splitlines() if line.split() and line.split()[0]==image]
    if len(checks)!=1 or expected not in checks[0] or ' complete ' not in checks[0] or checks[0].split()[-1]!='true':
        raise ValueError('cached image is not complete and unpacked')
    return dict(image=image,manifest_digest=actual,config_digest=config_digest,unpacked=True,source='live containerd k8s.io target + content hash + images check')


def select_runtime_pod(pods,node,owner_uid):
    """Never use the arbitrary first Pod chosen by kubectl exec ds/name."""
    matches=[pod['metadata']['name'] for pod in pods
             if pod.get('spec',{}).get('nodeName')==node
             and pod.get('status',{}).get('phase')=='Running'
             and any(owner.get('uid')==owner_uid
                     for owner in pod.get('metadata',{}).get('ownerReferences',[]))]
    if len(matches)!=1:
        raise ValueError('one Running KETRIS runtime Pod required on node '+node)
    return matches[0]


def runtime_exec_prefix(kube,p):
    namespace=p['runtime_namespace']
    daemonset=kube.get('daemonset',p['runtime_daemonset'],namespace)
    pods=kube.get('pods',namespace=namespace,
                  extra=('--field-selector','spec.nodeName='+p['node']))['items']
    pod=select_runtime_pod(pods,p['node'],daemonset['metadata']['uid'])
    return ['-n',namespace,'exec',pod,'--']


def read_cached_image(kube,p):
    # Existing KETRIS node runtime is privileged/hostPID. This constant command
    # reads its host CRI cache; it does not install tools or change privileges.
    prefix=runtime_exec_prefix(kube,p)+['nsenter','-t','1','-m','--','/usr/bin/ctr','-n','k8s.io']
    listing=kube.call(prefix+['images','list'])
    rows=[line.split() for line in listing.splitlines() if line.split() and line.split()[0]==p['image']]
    if len(rows)!=1 or len(rows[0])<3:raise ValueError('exact cached workload image not verified: '+p['image'])
    target=rows[0][2]
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',target):raise ValueError('invalid current image target digest')
    manifest=kube.call(prefix+['content','get',target])
    checked=kube.call(prefix+['images','check'])
    return verify_image_cache(p['image'],listing,manifest,checked)


def inspect_dcgm_settings(container,csv_text):
    env=dict(x.split('=',1) for x in container.get('Config',{}).get('Env',[]) if '=' in x)
    interval=env.get('DCGM_EXPORTER_INTERVAL','30000')
    args=container.get('Args',[])
    for index,arg in enumerate(args):
        if arg in ('-c','--collect-interval'):
            if index+1>=len(args):raise ValueError('DCGM interval argument lacks a value')
            interval=args[index+1]
        elif arg.startswith(('-c=','--collect-interval=')):interval=arg.split('=',1)[1]
    interval=int(interval)
    if interval<=0:raise ValueError('invalid DCGM collection interval')
    fields=set()
    for line in csv_text.splitlines():
        name=line.strip().split(',',1)[0].strip()
        if name=='DCGM_FI_PROF_GR_ENGINE_ACTIVE':fields.add(1001)
        if name=='DCGM_FI_PROF_SM_ACTIVE':fields.add(1002)
    return dict(collection_interval_ms=interval,profiling_fields=sorted(fields),csv_sha256=hashlib.sha256(csv_text.encode()).hexdigest())


def matching_host_bindings(container,url):
    """Select actual published host endpoint, not Docker's container-port filter."""
    parsed=urllib.parse.urlparse(url)
    host=parsed.hostname
    port=parsed.port or (443 if parsed.scheme=='https' else 80)
    hosts={'127.0.0.1':{'','0.0.0.0','127.0.0.1'},
           '::1':{'','::','::1'},
           'localhost':{'','0.0.0.0','127.0.0.1','::','::1'}}
    if host not in hosts:
        raise ValueError('local exporter address required')
    matches=[]
    for container_port,bindings in container.get('NetworkSettings',{}).get('Ports',{}).items():
        if not container_port.endswith('/tcp'):
            continue
        for binding in bindings or []:
            if str(binding.get('HostPort'))==str(port) and binding.get('HostIp','') in hosts[host]:
                matches.append(dict(container_port=container_port,
                                    host_ip=binding.get('HostIp',''),host_port=port))
    return sorted(matches,key=lambda item:(item['container_port'],item['host_ip']))


def read_dcgm_settings(kube,p):
    url=urllib.parse.urlparse(p['dcgm_url'])
    if url.hostname not in ('127.0.0.1','localhost','::1'):raise ValueError('remote exporter collection configuration cannot be verified by the local adapter')
    program=r'''
import io,json,subprocess,sys,tarfile
from gpu_util.runner import matching_host_bindings
def call(args):return subprocess.check_output(['/usr/bin/docker']+args)
ids=call(['ps','-q']).decode().split()
items=json.loads(call(['inspect']+ids)) if ids else []
matches=[(item,matching_host_bindings(item,sys.argv[1])) for item in items]
matches=[(item,bindings) for item,bindings in matches if bindings]
if len(matches)!=1:raise RuntimeError('exporter container not unique for the configured host endpoint')
item,bindings=matches[0]
env=dict(x.split('=',1) for x in item['Config'].get('Env',[]) if '=' in x)
args=item.get('Args',[]);path=env.get('DCGM_EXPORTER_COLLECTORS','/etc/dcgm-exporter/default-counters.csv');selected=[]
for index,arg in enumerate(args):
 if arg in ('-f','--collectors') and index+1<len(args):path=args[index+1]
 if arg.startswith(('-f=','--collectors=')):path=arg.split('=',1)[1]
 if arg in ('-c','--collect-interval') and index+1<len(args):selected.extend([arg,args[index+1]])
 if arg.startswith(('-c=','--collect-interval=')):selected.append(arg)
with tarfile.open(fileobj=io.BytesIO(call(['cp',item['Id']+':'+path,'-']))) as archive:
 files=[x for x in archive.getmembers() if x.isfile()]
 if len(files)!=1:raise RuntimeError('collector CSV is ambiguous')
 text=archive.extractfile(files[0]).read().decode()
print(json.dumps(dict(container_id=item['Id'],image_id=item['Image'],host_bindings=bindings,docker_config={'Config':{'Env':['DCGM_EXPORTER_INTERVAL='+env['DCGM_EXPORTER_INTERVAL']] if 'DCGM_EXPORTER_INTERVAL' in env else []},'Args':selected},csv_text=text)))
'''
    observed=json.loads(kube.call(runtime_exec_prefix(kube,p)+['nsenter','-t','1','-m','--','/usr/bin/env','PYTHONPATH='+str(ROOT),'PYTHONDONTWRITEBYTECODE=1','/usr/bin/python3','-c',program,p['dcgm_url']]))
    settings=inspect_dcgm_settings(observed['docker_config'],observed['csv_text'])
    settings.update(container_id=observed['container_id'],image_id=observed['image_id'],host_bindings=observed['host_bindings'])
    return settings


def foreign_workload_evidence(kube,owner=None):
    """Keep inactive, owner-linked gated Pods without treating them as load."""
    ignored=[];blocked=[];workloads={}
    for pod in kube.get('pods',extra=('-A',))['items']:
        meta=pod['metadata'];spec=pod['spec'];phase=pod.get('status',{}).get('phase')
        if phase not in ('Pending','Running'):continue
        if owner is not None and meta.get('labels',{}).get(OWNER)==owner:continue
        keys={key for c in spec.get('containers',[]) for section in ('requests','limits')
              for key in c.get('resources',{}).get(section,{})}
        if not any(key.startswith(('keti.re.kr/mig-','nvidia.com/','keti.re.kr/lsu')) for key in keys):continue
        gates={g.get('name') for g in spec.get('schedulingGates',[])}
        matches=[]
        if phase=='Pending' and not spec.get('nodeName') and 'kueue.x-k8s.io/admission' in gates:
            ns=meta['namespace']
            if ns not in workloads:workloads[ns]=kube.get('workloads',namespace=ns)['items']
            matches=[w for w in workloads[ns] if any(o.get('kind')=='Pod' and o.get('uid')==meta['uid']
                     and o.get('controller') is True for o in w['metadata'].get('ownerReferences',[]))]
        if len(matches)==1:
            w=matches[0];status=w.get('status',{})
            active=any(c.get('type') in ('Admitted','QuotaReserved') and c.get('status')=='True' for c in status.get('conditions',[]))
            if w.get('spec',{}).get('active') is False and status.get('admission') is None and not active:
                ignored.append(dict(pod_uid=meta['uid'],workload_uid=w['metadata']['uid'],namespace=meta['namespace'],pod_name=meta['name']))
                continue
        blocked.append(meta['namespace']+'/'+meta['name'])
    if blocked:raise ValueError('active or unproven foreign GPU requests: '+','.join(blocked))
    return dict(inactive_gated=ignored)


def verify_idle_owned_mps(pids,records,inventory):
    expected={entry['uuid']:entry for entry in inventory['migs']}
    if len(records)!=len({row.get('pid') for row in records}) or set(pids)!={row.get('pid') for row in records}:
        raise ValueError('unproven GPU compute process present')
    for row in records:
        entry=expected.get(row.get('mig_uuid'),{})
        uuid=entry.get('uuid','');generation=entry.get('generation','')
        unit='ketris-mps-'+hashlib.sha256(uuid.encode()).hexdigest()[:16]+'-'+generation[:8]+'.service'
        if (not uuid.startswith('MIG-') or not generation or row.get('generation')!=generation or
            row.get('unit')!=unit or row.get('exe')!='/usr/bin/nvidia-cuda-mps-server' or row.get('clients')!=[]):
            raise ValueError('GPU MPS server has active clients or unverified ownership')
    return records


def read_idle_owned_mps(kube,p):
    program=r'''
from pathlib import Path
import hashlib,json,os,subprocess,sys
rows=[]
for entry in json.loads(sys.argv[1])['migs']:
 uuid=entry['uuid'];generation=entry['generation'];suffix=hashlib.sha256(uuid.encode()).hexdigest()[:16]+'-'+generation[:8]
 base=Path('/var/lib/ketris-mig/mps')/suffix;marker=base/'owner.json'
 value=json.loads(marker.read_text());unit='ketris-mps-'+suffix+'.service'
 if (value.get('mig_uuid'),value.get('generation'),value.get('unit'))!=(uuid,generation,unit):raise ValueError('MPS ownership marker mismatch')
 pidfile=base/'pipe/nvidia-cuda-mps-control.pid'
 if not pidfile.exists():continue
 control=Path('/proc')/pidfile.read_text().strip()
 if not control.exists():continue
 if (control/'cgroup').read_text().strip().split('/')[-1]!=unit:raise ValueError('MPS control process unit mismatch')
 env={**os.environ,'CUDA_MPS_PIPE_DIRECTORY':str(base/'pipe')}
 def command(text):return subprocess.check_output(['nvidia-cuda-mps-control'],input=text+'\n',env=env,text=True,timeout=2).strip().split()
 for pid in command('get_server_list'):
  if not pid.isdigit():raise ValueError('invalid MPS server PID')
  proc=Path('/proc')/pid
  if (proc/'cgroup').read_text().strip().split('/')[-1]!=unit:raise ValueError('MPS server process unit mismatch')
  rows.append(dict(pid=int(pid),exe=os.readlink(proc/'exe'),mig_uuid=uuid,generation=generation,unit=unit,clients=command('get_client_list '+pid)))
print(json.dumps(rows))
'''
    return json.loads(kube.call(runtime_exec_prefix(kube,p)+['nsenter','-t','1','-m','--','/usr/bin/python3','-c',program,json.dumps(p['inventory'])]))


def precheck(p,mode,kube=None):
    """Nine real prerequisites; all checks execute even when an earlier one fails."""
    from .metrics import parse_prometheus
    kube=kube or Kube();checks=[]
    def check(name,fn):
        try:detail=fn();checks.append(dict(name=name,status='PASS',detail=detail))
        except Exception as e:checks.append(dict(name=name,status='FAIL',detail=str(e)))
    def gpu():
        r=subprocess.run(['nvidia-smi','--query-gpu=uuid,name,driver_version,mig.mode.current','--format=csv,noheader'],capture_output=True,text=True,timeout=5,check=True)
        lines=[x for x in r.stdout.splitlines() if p['gpu_uuid'] in x]
        if len(lines)!=1:raise ValueError('target GPU not unique/present')
        enabled='Enabled' in lines[0]
        if enabled!=(mode=='edge'):raise ValueError('mode '+mode+' needs MIG '+('Enabled' if mode=='edge' else 'Disabled')+'; observed '+lines[0])
        return lines[0]
    check('GPU identity and driver mode',gpu)
    def inventory():
        if mode=='edge':p['inventory']=read_catalog(kube,p)
        else:p['inventory']=dict(gpu_uuid=p['gpu_uuid'],total_sm=188,migs=[dict(uuid=p['gpu_uuid'],sm=188)])
        return p['inventory']
    check('Current 188SM inventory / fixed topology',inventory)
    def node_resources():
        node=kube.get('node',p['node']);alloc=node['status'].get('allocatable',{})
        required={m['resource_name']:100 for m in p['inventory']['migs']} if mode=='edge' else {p['solo_resource']:p['solo_units']}
        if mode=='edge' and len(required)!=4:raise ValueError('MIG resource catalog incomplete')
        for k,v in required.items():
            if int(alloc.get(k,0))<v:raise ValueError('node resource unavailable: '+k)
        return {k:alloc[k] for k in required}
    check('KETRIS device-plugin resource registration',node_resources)
    def assets():
        if not (Path(p['model_path'])/'config.json').is_file():raise ValueError('cached model config absent: '+p['model_path'])
        if not (Path(p['site_packages'])/'torch'/'version.py').is_file():raise ValueError('isolated CUDA Python packages absent: '+p['site_packages'])
        version=(Path(p['site_packages'])/'torch'/'version.py').read_text()
        if not re.search(r'cuda\s*(?::[^=]+)?=\s*[\'\"]\d',version):raise ValueError('torch CUDA build not verified (CPU Torch is insufficient)')
        if not (Path(p['site_packages'])/'peft'/'__init__.py').is_file():raise ValueError('PEFT dependency absent for actual LoRA training')
        manifest=[]
        for path in sorted(Path(p['model_path']).iterdir()):
            if path.name.endswith(('.json','.safetensors','.txt')):
                sha=hashlib.sha256()
                with path.open('rb') as f:
                    for chunk in iter(lambda:f.read(1048576),b''):sha.update(chunk)
                manifest.append(dict(name=path.name,bytes=path.stat().st_size,sha256=sha.hexdigest()))
        p['asset_manifest']=manifest
        packages=Path(p['site_packages']);sha=hashlib.sha256()
        for path in sorted(packages.rglob('*')):
            if path.is_file() and (path.name.endswith('.py') or '.so' in path.name or path.name=='METADATA'):
                sha.update(str(path.relative_to(packages)).encode())
                with path.open('rb') as f:
                    for chunk in iter(lambda:f.read(1048576),b''):sha.update(chunk)
        p.setdefault('execution_manifest',{})['package_sha256']=sha.hexdigest()
        p['execution_manifest']['tool_sha256']=digest({x.name:hashlib.sha256(x.read_bytes()).hexdigest() for x in sorted((ROOT/'gpu_util').glob('*.py'))})
        return dict(model=p['model_path'],gpu_python=p['site_packages'])
    check('GPU model / CUDA worker assets',assets)
    def image():
        observed=read_cached_image(kube,p)
        p.setdefault('execution_manifest',{})['image_identity']=observed
        program="import hashlib;print(hashlib.sha256(open('/var/lib/ketris-mig/lib/libbless.so','rb').read()).hexdigest())"
        runtime_sha=kube.call(runtime_exec_prefix(kube,p)+['python3','-c',program]).strip()
        if not re.fullmatch('[0-9a-f]{64}',runtime_sha):raise ValueError('observed KETRIS runtime digest missing')
        p['execution_manifest']['ketris_runtime_sha256']=runtime_sha
        source_hashes=read_runtime_source_hashes(kube,p)
        p['execution_manifest']['ketris_mig_service_sha256']=source_hashes['service.py']
        p['execution_manifest']['ketris_mig_modules_sha256']=source_hashes
        return observed
    check('Cached execution image digest',image)
    def queue():
        lq=kube.get('localqueue',p['queue_name'],p['namespace'])
        cq=kube.get('clusterqueue',lq['spec']['clusterQueue'])
        required={m.get('resource_name'):100 for m in p['inventory']['migs']} if mode=='edge' else {p['solo_resource']:p['solo_units']}
        check_queue_resources(cq,required,mode)
        return dict(local_queue=lq['metadata']['name'],cluster_queue=cq['metadata']['name'],resources=sorted(required),admission_checks=cq['spec'].get('admissionChecks',[]))
    check('Existing queue quota / admission contract',queue)
    def reservation():
        if mode=='solo':return 'LSU reservation path; actual workload receipt checked during execution'
        if p.get('resource_pool_url') and p.get('scheduler_decisions_url'):
            health=json.loads(http(p['resource_pool_url'].rstrip('/')+'/health'))
            if health.get('mig_reservation_api')!=1:raise ValueError('existing RPM has not enabled MIG reservation support')
            if len(p['inventory']['migs'])!=4:raise ValueError('current MIG inventory missing')
            states=read_mig_pool_states(p)
            for mig in p['inventory']['migs']:
                state=states[mig['uuid']]
                if (state.get('capacity'),state.get('generation'),state.get('resource_key'))!=(100,mig['generation'],mig['resource_name']):
                    raise ValueError('RPM current MIG identity/capacity differs from KETRIS catalog')
            data=json.loads(http(p['scheduler_decisions_url']+'?limit=1'))
            if not isinstance(data.get('items'),list):raise ValueError('scheduler decision evidence unavailable')
            return dict(source='existing scheduler decisions + existing RPM MIG records',partitions=states)
        # No trust in an operator boolean: require an actual external adapter.
        url=p.get('reservation_evidence_url')
        if not url:raise ValueError('MIG reserve/release evidence source is not configured in this test; this is not a measured scheduler execution failure. Existing source audit found LSU-only reservation reporting; queue/scheduler changes excluded.')
        x=json.loads(http(url.rstrip('/')+'/capabilities'))
        if x.get('resource_kind')!='MIG_SHARE' or x.get('status')!='READY':raise ValueError('live MIG reservation support not verified')
        return x
    check('Same-workload MIG reservation support',reservation)
    def counters():
        settings=read_dcgm_settings(kube,p)
        p['dcgm_observed']=settings
        if settings['collection_interval_ms']!=1000 or settings['profiling_fields']!=[1001,1002]:
            raise ValueError('actual DCGM config does not meet 1s /1001+1002: '+json.dumps(settings))
        values=resolve_counters(parse_prometheus(http(p['dcgm_url'],timeout=2)),p['inventory'])
        if not p['inventory']['migs'] or any(set(values.get(x['uuid'],{}))!={'gr','sm'} for x in p['inventory']['migs']):raise ValueError('DCGM1001/1002 missing for a required instance')
        return dict(source=p['dcgm_url'],values=values)
    check('Actual per-instance DCGM1001 /1002',counters)
    def foreign():
        proof=foreign_workload_evidence(kube)
        r=subprocess.run(['nvidia-smi','--id='+p['gpu_uuid'],'--query-compute-apps=pid','--format=csv,noheader,nounits'],capture_output=True,text=True,check=True,timeout=5)
        idle=[]
        if r.stdout.strip():
            if mode!='edge':raise ValueError('other GPU compute processes present: '+r.stdout.strip())
            pids=[int(value.strip()) for value in r.stdout.splitlines()]
            idle=verify_idle_owned_mps(pids,read_idle_owned_mps(kube,p),p['inventory'])
        return dict(no_active_foreign_gpu_load=True,idle_owned_mps=idle,**proof)
    check('Foreign workload / device ownership',foreign)
    return dict(version=VERSION,at=datetime.now(timezone.utc).isoformat(),mode=mode,status='PASS' if all(x['status']=='PASS' for x in checks) else 'FAIL',checks=checks,protocol=p)


def print_precheck(result):
    print('='*100+'\n Program Name : Util_Measure ('+VERSION+')\n'+'='*100)
    for i,c in enumerate(result['checks'],1):
        print('[CHECK %d/9] %-56s %s'%(i,c['name'],c['status']),flush=True)
        if c['status']!='PASS':print('  '+str(c['detail']),flush=True)
    print('Precheck : '+result['status'],flush=True)


def workload_signature(p):
    return digest({k:p.get(k) for k in ('model_path','asset_manifest','image','python','site_packages','execution_manifest','input_tokens','output_tokens','seed','assignments','infer_slo_ms','training_mode','lora_rank','lora_alpha','lora_dropout','lora_target_modules')})


def metadata(p):
    return dict(protocol_id=p['protocol_id'],gpu_uuid=p['gpu_uuid'],workload_signature=workload_signature(p),field_id=1001)


def merge_solo_results(rows,p,runs,formal_eligible):
    reasons=[];merged=[]
    for a in p['assignments']:
        rr=[x for x in rows if x.get('workload_id')==a['id']]
        if len(rr)!=runs or {x.get('repeat') for x in rr}!=set(range(1,runs+1)):
            reasons.append('SOLO_REPEAT_COUNT:'+a['id']);continue
        if any(x.get('status')!='VALID' or x.get('concurrency')!='PASS' or x.get('performance')!='PASS' for x in rr):
            reasons.append('SOLO_VALIDITY_OR_SLO_FAILED:'+a['id']);continue
        merged.append(dict(workload_id=a['id'],status='VALID',gr_mean_pct=statistics.mean(x['gr_mean_pct'] for x in rr),sm_mean_pct=statistics.mean(x['sm_mean_pct'] for x in rr)))
    if len(rows)!=7*runs or len(merged)!=7:reasons.append('SOLO_INCOMPLETE')
    valid=not reasons
    return dict(kind='gpu-solo',status='VALID' if valid else 'INVALID',rows=merged,repeats=rows,
        concurrency='PASS' if valid else 'FAIL',performance='PASS' if valid else 'FAIL',
        formal_eligible=valid and formal_eligible and all(r.get('formal_eligible') for r in rows),reasons=reasons,
        gr_mean_pct=statistics.mean(x['gr_mean_pct'] for x in merged) if valid else None,
        sm_mean_pct=statistics.mean(x['sm_mean_pct'] for x in merged) if valid else None,**metadata(p))


def new_result_dir(root,prefix):
    out=Path(root).resolve()/ (prefix+'_'+datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:6])
    out.mkdir(parents=True,exist_ok=False);return out


def state_digest(pods,catalog):
    projection=[dict(uid=x['metadata']['uid'],resources=[c.get('resources') for c in x['spec']['containers']],annotations={k:v for k,v in x['metadata'].get('annotations',{}).items() if k.startswith('ketris.re.kr/')},images=[c.get('imageID') for c in x['status'].get('containerStatuses',[])]) for x in pods]
    return digest(dict(pods=sorted(projection,key=lambda x:x['uid']),inventory=catalog))


def validate_runtime_partitions(partitions,pods,p):
    """Verify actual MIG feeder domains and peer budgets, not configured intent."""
    by_id={x['metadata']['labels']['ketris.re.kr/selfcheck-workload']:x['metadata']['uid'] for x in pods}
    for index,mig in enumerate(p['inventory']['migs']):
        matches=[x for x in partitions if x.get('mig_uuid')==mig['uuid']]
        if len(matches)!=1 or matches[0].get('manager_state')!='running':raise ValueError('MIG runtime domain unavailable')
        tenants=matches[0].get('tenants',[]);expected=[a for a in p['assignments'] if a['partition']==index]
        if len(tenants)!=len(expected):
            kind='DUP_ALLOC' if len(tenants)>len(expected) else 'MISSING_RUNTIME_PEER'
            raise ValueError('%s / PLAN_MISMATCH: MIG %s runtime peers expected=%s actual=%s'%(kind,mig['uuid'],len(expected),len(tenants)))
        denom=sum(a['time_weight'] for a in expected)
        for a in expected:
            rows=[x for x in tenants if x.get('pod_uid')==by_id[a['id']]]
            if len(rows)!=1:raise ValueError('DUP_ALLOC / missing runtime binding')
            row=rows[0]
            if (row.get('time_weight'),row.get('space_percent'),row.get('budget_us'),row.get('actual_cuda_uuid'))!=(a['time_weight'],a['space_percent'],10000*a['time_weight']//denom,mig['uuid']):
                raise ValueError('CONFIG_CHANGED / runtime allocation differs from fixed plan')


def read_runtime_partitions(kube,p):
    program="import json,pathlib;print(json.dumps([json.loads(x.read_text()) for x in pathlib.Path('/var/lib/ketris-mig/partitions').glob('*.json')]))"
    return json.loads(kube.call(runtime_exec_prefix(kube,p)+['python3','-c',program]))


def read_runtime_source_hashes(kube,p):
    program="import hashlib,json,pathlib,ketris_mig.service;root=pathlib.Path(ketris_mig.service.__file__).parent;print(json.dumps({x.name:hashlib.sha256(x.read_bytes()).hexdigest() for x in sorted(root.glob('*.py'))}))"
    value=json.loads(kube.call(runtime_exec_prefix(kube,p)+['python3','-c',program]))
    if (not isinstance(value,dict) or not {'service.py','feeder.py','bindings.py'}<=set(value) or
        any(not re.fullmatch(r'[A-Za-z0-9_]+\.py',name) or not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha) for name,sha in value.items())):
        raise ValueError('observed KETRIS MIG source digests incomplete or invalid')
    return value


def record_runtime_partitions(out,partitions,pods,p):
    try:validate_runtime_partitions(partitions,pods,p)
    except Exception as error:
        atomic_json(out/'runtime-failure.json',dict(observed_at=datetime.now(timezone.utc).isoformat(),reason=str(error),
                    partitions=partitions,pod_uids=[pod['metadata']['uid'] for pod in pods]))
        raise
    atomic_json(out/'runtime-latest.json',partitions)


def read_runtime_failure_details(kube,p):
    program="import json,pathlib;root=pathlib.Path('/var/lib/ketris-mig');print(json.dumps(dict(bindings={x.name:json.loads(x.read_text()) for x in (root/'bindings').glob('*.json')},checkpoint=json.loads(pathlib.Path('/var/lib/kubelet/device-plugins/kubelet_internal_checkpoint').read_text()))))"
    return json.loads(kube.call(runtime_exec_prefix(kube,p)+['python3','-c',program]))


def observe_pods(kube,p,owner):
    return kube.get('pods',namespace=p['namespace'],extra=('-l',OWNER+'='+owner))['items']


def owned_cleanup(kube,p,created,owner):
    errors=[]
    for obj in reversed(created):
        kind,name,uid=obj
        try:
            current=kube.get(kind,name,p['namespace'])
            if not is_owned(current,owner,uid):raise ValueError('ownership/UID changed; preserved '+kind+'/'+name)
            # UID precondition is enforced by API delete, avoiding get/delete races.
            kube.call(['delete','--raw','/apis/'+('batch/v1' if kind=='job' else 'apps/v1')+'/namespaces/'+p['namespace']+'/'+('jobs' if kind=='job' else 'deployments')+'/'+name,'-f','-'],dict(apiVersion='v1',kind='DeleteOptions',preconditions={'uid':uid},propagationPolicy='Foreground'))
        except Exception as e:errors.append(str(e))
    return errors


def training_may_start(assignments,requests,stopped):
    if stopped or any(not row.get('ok') for row in requests):
        raise ValueError('LOAD_STOPPED: inference failed before training submission')
    expected={a['id'] for a in assignments if a['role']=='infer'}
    return expected<={row['workload_id'] for row in requests if row.get('ok')}


def validate_admissions(workloads,pods,created,assignments,owner):
    """Require one admitted Workload for every actual Job/Pod identity."""
    expected={a['id'] for a in assignments}
    pod_ids=[p['metadata'].get('labels',{}).get('ketris.re.kr/selfcheck-workload') for p in pods]
    if len(pod_ids)!=len(expected) or set(pod_ids)!=expected:
        raise ValueError('PLAN_MISMATCH: actual Pods do not cover each workload once')
    by_uid={p['metadata']['uid']:p['metadata']['labels']['ketris.re.kr/selfcheck-workload'] for p in pods}
    names={(owner+'-'+wid)[:63]:wid for wid in expected}
    for _kind,name,uid in created:
        if name in names:by_uid[uid]=names[name]
    groups={wid:[] for wid in expected}
    for workload in workloads:
        identities={by_uid[o['uid']] for o in workload['metadata'].get('ownerReferences',[]) if o.get('uid') in by_uid}
        if not identities:continue
        if len(identities)!=1:raise ValueError('DUP_ALLOC: admission has multiple workload owners')
        conditions=[c for c in workload.get('status',{}).get('conditions',[]) if c.get('type')=='Admitted']
        if len(conditions)!=1 or conditions[0].get('status')!='True':
            raise ValueError('not every actual workload is admitted')
        groups[next(iter(identities))].append(workload)
    if any(len(rows)!=1 for rows in groups.values()):
        raise ValueError('DUP_ALLOC / missing admission: every workload needs exactly one approval')
    selected=[groups[a['id']][0] for a in assignments]
    uids=[w['metadata']['uid'] for w in selected]
    if len(set(uids))!=len(uids):raise ValueError('DUP_ALLOC: duplicate admission UID')
    return selected


def validate_admission_release(original,current):
    """Kueue quota remains held while status.admission is present."""
    expected={w['metadata']['uid'] for w in original}
    if not expected or len(expected)!=len(original):raise ValueError('original admission UIDs absent/duplicate')
    remaining={w['metadata']['uid']:w for w in current if w['metadata']['uid'] in expected}
    active=[]
    for uid,w in remaining.items():
        admitted=any(c.get('type')=='Admitted' and c.get('status')=='True' for c in w.get('status',{}).get('conditions',[]))
        if admitted or w.get('status',{}).get('admission') is not None:active.append(uid)
    if active:raise ValueError('Kueue quota still reserved for original Workloads: '+','.join(sorted(active)))
    return dict(status='RELEASED',original_uids=sorted(expected),deleted_uids=sorted(expected-set(remaining)),
                released_uids=sorted(remaining))


def validate_reservations(receipts,pods,assignments):
    expected={a['id'] for a in assignments}
    labels=[pod['metadata'].get('labels',{}) for pod in pods]
    actual=[label.get('ketris.re.kr/selfcheck-workload') for label in labels]
    ids=[label.get('keti.re.kr/workload-id') for label in labels]
    if (len(actual)!=len(expected) or set(actual)!=expected or
            any(not isinstance(wid,str) or not wid for wid in ids) or len(set(ids))!=len(expected)):
        raise ValueError('DUP_ALLOC / PLAN_MISMATCH: every workload requires a unique reservation ID')
    reserved=[receipt.get('workload_id') for receipt in receipts if receipt.get('state')=='RESERVED']
    if len(receipts)!=len(ids) or len(reserved)!=len(ids) or set(reserved)!=set(ids):
        raise ValueError('same workload IDs not actually RESERVED exactly once')
    return set(ids)


def read_mig_pool_states(p):
    base=p['resource_pool_url'].rstrip('/')+'/pool/mig/status?'
    return {mig['uuid']:json.loads(http(base+urllib.parse.urlencode({'device_id':p['node'],'partition_id':mig['uuid']})))
            for mig in p['inventory']['migs']}


def validate_scheduler_reservations(p,assignments,pods,admissions,decisions,pool_states,phase):
    if phase not in ('RESERVED','RELEASED'):raise ValueError('unsupported reservation phase')
    if len(admissions)!=len(assignments):raise ValueError('admission identity coverage differs')
    pod_map={pod['metadata']['labels']['ketris.re.kr/selfcheck-workload']:pod for pod in pods}
    if len(pod_map)!=len(assignments) or len(pods)!=len(assignments):raise ValueError('Pod identity coverage differs')
    proofs=[];seen=set()
    for a,admission in zip(assignments,admissions):
        wid=pod_map[a['id']]['metadata']['labels'].get('keti.re.kr/workload-id')
        if not wid or wid in seen:raise ValueError('missing/duplicate external workload identity')
        seen.add(wid);mig=p['inventory']['migs'][a['partition']]
        rows=[row for row in decisions if row.get('kueue_uid')==admission['metadata']['uid'] and row.get('workload_id')==wid and row.get('decision')=='APPROVED']
        if len(rows)!=1:raise ValueError('actual scheduler approval missing/duplicate')
        row=rows[0];plan=row.get('plan',{});receipt=row.get('resource_pool',{})
        actual=(plan.get('node_name'),plan.get('partition_id'),plan.get('resource'),plan.get('generation'),plan.get('amount'))
        expected=(p['node'],mig['uuid'],mig['resource_name'],mig['generation'],a['space_percent'])
        if actual!=expected or receipt.get('state')!=phase or receipt.get('result_code')!=0:raise ValueError('scheduler MIG reservation identity/state differs')
        if phase=='RELEASED' and (receipt.get('released',{}).get('state'),receipt.get('released',{}).get('result_code'))!=('RELEASED',0):
            raise ValueError('release not explicitly confirmed by gRPC')
        server=[record for record in pool_states[mig['uuid']].get('records',[]) if record.get('decision_id')==row['decision_id']]
        if len(server)!=1:raise ValueError('actual RPM reservation missing/duplicate')
        stored=server[0]
        if tuple(stored.get(k) for k in ('node','partition_id','resource_key','generation','amount'))!=expected or stored.get('workload_id')!=wid or stored.get('state')!=phase:
            raise ValueError('actual RPM record differs from scheduler/Pod identity')
        proofs.append(dict(workload_id=wid,decision_id=row['decision_id'],state=phase,partition_id=mig['uuid'],scheduler=row,resource_pool=stored))
    return proofs


def fetch_scheduler_reservations(p,assignments,pods,admissions,phase):
    decisions=json.loads(http(p['scheduler_decisions_url']+'?limit=500'))['items']
    states=read_mig_pool_states(p)
    return validate_scheduler_reservations(p,assignments,pods,admissions,decisions,states,phase)


def run_trial(p,assignments,mode,out,warmup,duration,runs,kube=None):
    """Actual execution, only entered after all external prerequisites passed."""
    from .metrics import aggregate_run,parse_prometheus
    kube=kube or Kube();owner='ku-'+uuid.uuid4().hex[:12];created=[];stop=threading.Event();threads=[];requests=[];pending_requests={};request_lock=threading.Lock();errors=[];observations=[];reserved_ids=set()
    out.mkdir(parents=True,exist_ok=False);atomic_json(out/'protocol.json',p)
    manifests=[]
    for a in assignments:
        work=out/a['id'];work.mkdir()
        cfg=dict(role=a['role'],id=a['id'],model_path='/model',target_cuda_uuid=p['gpu_uuid'] if mode=='solo' else p['inventory']['migs'][a['partition']]['uuid'],protocol_id=p['protocol_id'],input_tokens=p['input_tokens'],output_tokens=p['output_tokens'],batch_size=1,seed=p['seed'],listen_port=8080,max_steps=1_000_000_000,checkpoint_dir='/evidence/'+a['id']+'/checkpoint',expected_runtime=mode=='edge')
        if a['role']=='train':cfg.update({k:p[k] for k in ('training_mode','lora_rank','lora_alpha','lora_dropout','lora_target_modules','checkpoint_max_bytes')})
        if mode=='edge':cfg['expected_runtime_sha256']=p['execution_manifest']['ketris_runtime_sha256']
        atomic_json(work/'worker-config.json',cfg)
        manifests.append(build_workload_manifest(p,a,owner,mode,str(out)))
    atomic_json(out/'manifests.json',manifests)
    def request_loop(a,url):
        while not stop.is_set():
            at=time.monotonic_ns();row=dict(workload_id=a['id'],start_ns=at,request_id=uuid.uuid4().hex)
            with request_lock:
                pending_requests[row['request_id']]=dict(row)
                with (out/'request-starts.jsonl').open('a') as starts:starts.write(json.dumps(row)+'\n')
            try:
                response=json.loads(http(url+'/generate',dict(request_id=row['request_id'],input_tokens=p['input_tokens'],output_tokens=p['output_tokens']),timeout=p['infer_slo_ms']/1000+10))
                if response.get('error') or response.get('generated_tokens')!=p['output_tokens']:raise ValueError('incomplete actual token response')
                row.update(response=response,ok=True)
            except Exception as e:row.update(ok=False,error=str(e))
            row['end_ns']=time.monotonic_ns();row['latency_ms']=(row['end_ns']-at)/1e6
            with request_lock:
                requests.append(row);pending_requests.pop(row['request_id'],None)
            if not row['ok']:errors.append('LOAD_STOPPED:'+a['id']);stop.set()
    relevant=[];reservation_pods=[]
    result={**metadata(p),'status':'INVALID','concurrency':'FAIL','performance':'FAIL','formal_eligible':False,'reasons':[]}
    try:
        # Record actual inference responses before introducing training load.
        deferred=[m for m in manifests if mode=='edge' and m['kind']=='Job']
        for manifest in [m for m in manifests if m not in deferred]:
            obj=json.loads(kube.call(['create','-f','-','-o','json'],manifest))
            created.append((obj['kind'].lower(),obj['metadata']['name'],obj['metadata']['uid']))
        deadline=time.monotonic()+p['start_timeout_s'];endpoints={}
        while len(endpoints)!=len(assignments):
            if stop.is_set():raise ValueError('LOAD_STOPPED: startup inference load failed')
            if time.monotonic()>deadline:raise TimeoutError('actual ready/progress startup timeout; preserve admission/pod evidence')
            pods=observe_pods(kube,p,owner);atomic_json(out/'startup-pods.json',pods)
            for pod in pods:
                wid=pod['metadata'].get('labels',{}).get('ketris.re.kr/selfcheck-workload');ip=pod.get('status',{}).get('podIP')
                if not ip or wid in endpoints:continue
                try:
                    s=json.loads(http('http://'+ip+':8080/status',timeout=.5))
                    a=next(x for x in assignments if x['id']==wid)
                    expected=p['gpu_uuid'] if mode=='solo' else p['inventory']['migs'][a['partition']]['uuid']
                    if s.get('ready') and s.get('actual_cuda_uuid')==expected:
                        if mode=='edge' and not s.get('runtime_evidence'):continue
                        endpoints[wid]='http://'+ip+':8080'
                        if a['role']=='infer':
                            t=threading.Thread(target=request_loop,args=(a,endpoints[wid]),daemon=True);t.start();threads.append(t)
                except Exception:pass
            if deferred:
                with request_lock:initial_requests=list(requests)
                atomic_json(out/'inference-before-training.json',initial_requests)
                if training_may_start(assignments,initial_requests,stop.is_set()):
                    for manifest in deferred:
                        if stop.is_set():raise ValueError('LOAD_STOPPED: training submission aborted')
                        obj=json.loads(kube.call(['create','-f','-','-o','json'],manifest))
                        created.append((obj['kind'].lower(),obj['metadata']['name'],obj['metadata']['uid']))
                    deferred=[]
            time.sleep(.5)
        # Kueue admission must be actual, not inferred from a running Pod.
        workloads=kube.get('workloads',namespace=p['namespace'])['items'];ownpods=observe_pods(kube,p,owner)
        relevant=validate_admissions(workloads,ownpods,created,assignments,owner)
        atomic_json(out/'admissions.json',relevant)
        if mode=='edge':
            reservation_pods=ownpods
            if p.get('scheduler_decisions_url'):
                receipts=fetch_scheduler_reservations(p,assignments,ownpods,relevant,'RESERVED')
            else:receipts=json.loads(http(p['reservation_evidence_url'].rstrip('/')+'/reservations?owner='+owner))
            atomic_json(out/'reservations-start.json',receipts)
            reserved_ids=validate_reservations(receipts,ownpods,assignments)
        baseline_config=state_digest(ownpods,p['inventory']);warm_end=time.monotonic()+warmup
        warm_deadline=warm_end+p['start_timeout_s']
        worker_pids={}
        samples=[];start_ns=None;end_ns=None;last_snapshot=0
        counter_stop=threading.Event();counter_errors=[];counter_thread=None
        def counter_loop():
            from .sampling import sample_window
            raw=(out/'dcgm-raw.jsonl').open('w');samplefile=(out/'samples.jsonl').open('w')
            def emit(row,sample):
                raw.write(json.dumps(row)+'\n');raw.flush()
                if 'transport_error' in row:errors.append('SCRAPE:'+row['transport_error'])
                samples.append(sample);samplefile.write(json.dumps(sample)+'\n');samplefile.flush()
            try:sample_window(start_ns,duration,lambda:collect_counter_sample(p),emit,counter_stop)
            except Exception as error:
                raw.write(json.dumps(dict(monotonic_ns=time.monotonic_ns(),text=getattr(error,'raw_text',None),integrity_error=str(error)))+'\n');raw.flush()
                counter_errors.append('COUNTER_INTEGRITY:'+str(error))
            finally:raw.close();samplefile.close()
        def get_status(item):
            wid,url=item
            return wid,json.loads(http(url+'/status',timeout=.7))
        try:
            with ThreadPoolExecutor(max_workers=7) as pool:
                while True:
                    now=time.monotonic();stamp=time.monotonic_ns()
                    if start_ns is None and now>=warm_end:
                        start_ns=stamp;end_ns=start_ns+int(duration*1e9)
                        counter_thread=threading.Thread(target=counter_loop,daemon=True);counter_thread.start()
                        print('  MEASURE start: '+owner+' duration='+str(duration)+'s',flush=True)
                    if counter_errors:raise ValueError(counter_errors[0])
                    if end_ns is not None and stamp>=end_ns:break
                    if start_ns is None and now>warm_deadline:raise TimeoutError('continuous warmup/progress never stabilized')
                    if stop.is_set():raise ValueError('load stopped before end')
                    try:
                        states=dict(pool.map(get_status,endpoints.items()))
                        restartmap={x['metadata']['labels']['ketris.re.kr/selfcheck-workload']:sum(c.get('restartCount',0) for c in x['status'].get('containerStatuses',[])) for x in ownpods}
                        for a in assignments:
                            state=states[a['id']];assessed=assess_fetched_state(state,a['role'],restartmap.get(a['id'],0),p['progress_timeout_s'])
                            if a['id'] in worker_pids and state.get('pid')!=worker_pids[a['id']]:raise ValueError('RESTART: actual worker PID changed')
                            worker_pids[a['id']]=state.get('pid')
                            expected=p['gpu_uuid'] if mode=='solo' else p['inventory']['migs'][a['partition']]['uuid']
                            if state.get('actual_cuda_uuid')!=expected:assessed['reasons'].append('PLAN_MISMATCH');assessed['ok']=False
                            if not assessed['ok']:raise ValueError(a['id']+':'+','.join(assessed['reasons']))
                        observations.append(dict(at_ns=stamp,states=states))
                    except Exception as e:
                        if start_ns is None:warm_end=time.monotonic()+warmup
                        else:raise ValueError('CONCURRENCY_BROKEN:'+str(e))
                    if now-last_snapshot>=5:
                        atomic_json(out/'foreign-isolation-latest.json',foreign_workload_evidence(kube,owner))
                        ownpods=observe_pods(kube,p,owner)
                        if len(ownpods)!=len(assignments):raise ValueError('CONCURRENCY_BROKEN: missing/extra Pod')
                        current=read_catalog(kube,p) if mode=='edge' else p['inventory']
                        if state_digest(ownpods,current)!=baseline_config:raise ValueError('CONFIG_CHANGED')
                        if read_dcgm_settings(kube,p)!=p['dcgm_observed']:raise ValueError('CONFIG_CHANGED: DCGM collector')
                        if mode=='edge':
                            partition_state=read_runtime_partitions(kube,p)
                            record_runtime_partitions(out,partition_state,ownpods,p)
                        last_snapshot=now;atomic_json(out/'pods-latest.json',ownpods)
                    time.sleep(max(0,now+1-time.monotonic()))
        finally:
            counter_stop.set()
            if counter_thread:counter_thread.join(timeout=5)
            if counter_thread and counter_thread.is_alive():raise TimeoutError('COUNTER_SAMPLER_DID_NOT_STOP')
        if counter_errors:raise ValueError(counter_errors[0])
        stop.set()
        for t in threads:t.join(p['infer_slo_ms']/1000+12)
        selected=[x for x in requests if start_ns<=x['start_ns']<end_ns]
        latency={};performance=True
        for a in assignments:
            if a['role']!='infer':continue
            rr=[x for x in selected if x['workload_id']==a['id']];vals=sorted(x['latency_ms'] for x in rr if x['ok'])
            q=vals[max(0,math.ceil(.95*len(vals))-1)] if vals else None
            passed=bool(vals) and all(x['ok'] for x in rr) and q<=p['infer_slo_ms']
            latency[a['id']]=dict(requests=len(rr),p95_ms=q,slo_ms=p['infer_slo_ms'],status='PASS' if passed else 'FAIL');performance &=passed
        result.update(aggregate_run(samples,p['inventory'],start_ns,duration))
        result.update(concurrency='PASS',performance='PASS' if performance else 'FAIL',formal_eligible=formal_window(warmup,duration,runs),inference=latency,errors=errors)
        result['formal_pass']=result['status']=='VALID' and performance and result['gr_mean_pct']>60 and result['formal_eligible']
    except Exception as e:
        result['reasons'].append(str(e));print('[FAIL] '+str(e),flush=True)
        if mode=='edge':
            try:atomic_json(out/'runtime-binding-failure.json',read_runtime_failure_details(kube,p))
            except Exception as capture_error:atomic_json(out/'runtime-binding-capture-error.json',dict(error=str(capture_error)))
    finally:
        stop.set()
        for t in threads:t.join(timeout=1)
        with request_lock:
            atomic_json(out/'requests.json',requests)
            atomic_json(out/'inflight-at-cleanup.json',dict(observed_monotonic_ns=time.monotonic_ns(),requests=list(pending_requests.values())))
        atomic_json(out/'progress.json',observations)
        result['cleanup_errors']=owned_cleanup(kube,p,created,owner)
        deadline=time.monotonic()+150
        while created and time.monotonic()<deadline:
            try:
                remaining=observe_pods(kube,p,owner)
                if not remaining:break
            except Exception as e:
                result['cleanup_errors'].append(str(e));break
            time.sleep(1)
        else:
            if created:result['cleanup_errors'].append('owned Pods did not terminate before cleanup deadline')
        checkpoint_proof={}
        for a in assignments:
            if a['role']=='train':
                try:
                    state=json.loads((out/a['id']/'state.json').read_text())
                    checkpoint_proof[a['id']]=state.get('checkpoint')
                    if not state.get('checkpoint'):raise ValueError('actual adapter checkpoint missing')
                except Exception as e:
                    if result.get('status')=='VALID':result['cleanup_errors'].append(a['id']+':'+str(e))
        result['checkpoint_proof']=checkpoint_proof
        if relevant:
            quota_deadline=time.monotonic()+60
            while True:
                try:
                    current_workloads=kube.get('workloads',namespace=p['namespace'])['items']
                    observed=[w for w in current_workloads if w['metadata']['uid'] in {x['metadata']['uid'] for x in relevant}]
                    atomic_json(out/'admissions-end.json',observed)
                    released=validate_admission_release(relevant,observed)
                    atomic_json(out/'quota-release.json',released)
                    result['quota_release']=released
                    break
                except Exception as e:
                    if time.monotonic()>=quota_deadline:
                        result['cleanup_errors'].append('QUOTA_NOT_RETURNED:'+str(e));break
                    time.sleep(1)
        if mode=='edge' and reserved_ids:
            release_deadline=time.monotonic()+60
            while True:
                try:
                    if p.get('scheduler_decisions_url'):
                        released=fetch_scheduler_reservations(p,assignments,reservation_pods,relevant,'RELEASED')
                    else:released=json.loads(http(p['reservation_evidence_url'].rstrip('/')+'/reservations?owner='+owner))
                    atomic_json(out/'reservations-end.json',released)
                    validate_released(released,reserved_ids)
                    break
                except Exception as e:
                    if time.monotonic()>=release_deadline:result['cleanup_errors'].append(str(e));break
                    time.sleep(1)
        if result['cleanup_errors']:result['status']='INVALID';result['formal_pass']=False;result['reasons'].append('CLEANUP_FAILED')
        atomic_json(out/'result.json',result)
    return result


def print_result(x):
    print(json.dumps(x,ensure_ascii=False,indent=2,allow_nan=False),flush=True)


def print_console_summary(data):
    """Capture-friendly values read from this measured result, never examples."""
    def number(value):
        return 'N/A' if not isinstance(value,(int,float)) or not math.isfinite(value) else '%.3f'%value
    print('='*84)
    print(' Program Name : Util_Measure ('+VERSION+')')
    print(' Result type : '+str(data.get('kind','unknown')))
    print(' Measurement : '+str(data.get('status','INVALID')))
    print(' Concurrency : '+str(data.get('concurrency','see individual trials')))
    print(' Inference SLO : '+str(data.get('performance','see individual trials')))
    print(' GR mean (%) : '+number(data.get('gr_mean_pct')))
    print(' SM mean (%) : '+number(data.get('sm_mean_pct'))+' (reference)')
    if data.get('kind')=='gpu-edge':
        print(' Target >60% : '+('PASS' if data.get('target_pass') else 'FAIL'))
        print(' Test protocol : '+('STANDARD' if data.get('formal_eligible') else 'DIAGNOSTIC / INCOMPLETE'))
        print(' Overall : '+('PASS' if data.get('formal_pass') else 'FAIL'))
        comparison=data.get('comparison',{})
        print(' Solo mean (%) : '+number(comparison.get('solo_mean_pct')))
        print(' Relative to solo (%) : '+number(comparison.get('relative_pct')))
    print(' Repeats recorded : '+str(data.get('runs_count',len(data.get('repeats',[])))))
    if data.get('kind')=='gpu-edge':
        print(' RUN  VALIDITY  CONCURRENCY  SLO   GR(%)    SM(%)   SAMPLES')
        for index,row in enumerate(data.get('rows',[]),1):
            print(' %3d  %-8s  %-11s  %-4s  %7s  %7s  %s/%s'%(index,row.get('status','INVALID'),
                  row.get('concurrency','FAIL'),row.get('performance','FAIL'),number(row.get('gr_mean_pct')),
                  number(row.get('sm_mean_pct')),row.get('valid_samples','?'),row.get('expected_samples','?')))
    for reason in data.get('reasons',[]):print(' Reason : '+str(reason))
    print('='*84,flush=True)


def require_compatible_baseline(p,baseline):
    if baseline.get('kind')!='gpu-solo' or baseline.get('status')!='VALID' or baseline.get('formal_eligible') is not True:
        raise ValueError('baseline must be a VALID standard solo measurement')
    for key,value in metadata(p).items():
        if baseline.get(key)!=value:raise ValueError('baseline differs from current workload/GPU: '+key)
    merged=merge_solo_results(baseline.get('repeats',[]),p,3,True)
    if merged['status']!='VALID' or not merged['formal_eligible']:
        raise ValueError('baseline requires all 21 valid solo trials, including SLO/progress evidence')
    expected={row['workload_id']:row for row in merged['rows']}
    actual=baseline.get('rows',[])
    if len(actual)!=7 or {row.get('workload_id') for row in actual}!=set(expected):
        raise ValueError('baseline must contain the seven matching workload identities')
    for row in actual:
        original=expected[row['workload_id']]
        if row.get('status')!='VALID' or any(not isinstance(row.get(k),(int,float)) or not math.isclose(row[k],original[k],rel_tol=1e-9,abs_tol=1e-9) for k in ('gr_mean_pct','sm_mean_pct')):
            raise ValueError('baseline summary disagrees with its measured repeats')
    if merged['gr_mean_pct']<=0:raise ValueError('baseline GR mean must be positive for comparison')
    return baseline


def main(argv=None):
    parser=argparse.ArgumentParser(description='Actual GPU KPI2. Precheck never changes queues, MIG mode or workloads.')
    parser.add_argument('mode',choices=['precheck','solo','edge','report'])
    parser.add_argument('--config',default=os.environ.get('KETRIS_GPU_TEST_CONFIG',str(ROOT/'gpu_util'/'protocol.example.json')))
    parser.add_argument('--phase',choices=['solo','edge'],default='edge',help='precheck target mode')
    parser.add_argument('--runs',type=int,default=3);parser.add_argument('--out',default='results')
    parser.add_argument('--warmup',type=int,default=120);parser.add_argument('--duration',type=int,default=600)
    parser.add_argument('--baseline');parser.add_argument('--result')
    parser.add_argument('--console',action='store_true',help='print compact measured values for terminal capture')
    args=parser.parse_args(argv)
    if args.runs<1 or args.warmup<0 or args.duration<1:parser.error('runs/duration must be positive and warmup nonnegative')
    if args.mode=='edge' and not args.baseline:parser.error('edge requires --baseline from the completed standard solo measurement')
    args.out=Path(args.out) if Path(args.out).is_absolute() else ROOT/args.out
    for name in ('baseline','result'):
        value=getattr(args,name)
        if value:setattr(args,name,str(Path(value) if Path(value).is_absolute() else ROOT/value))
    baseline=None
    if args.mode=='edge':
        baseline=json.loads(Path(args.baseline).read_text())
        if baseline.get('kind')!='gpu-solo' or baseline.get('status')!='VALID' or baseline.get('formal_eligible') is not True:
            raise ValueError('baseline must be a VALID standard solo measurement before starting edge')
    from .metrics import summarize_repeats,compare_baseline
    if args.mode=='report':
        if not args.result:parser.error('report requires --result JSON')
        pth=Path(args.result);data=json.loads(pth.read_text())
        if data.get('kind') not in ('gpu-solo','gpu-edge'):raise ValueError('unsupported result schema; legacy percentages cannot establish this KPI')
        if data['kind']=='gpu-edge':
            original_status=data.get('status')
            original_eligible=data.get('formal_eligible') is True
            checked=summarize_repeats(data.get('rows',[]),3)
            data.update(checked)
            data['formal_eligible']=data['formal_eligible'] and original_eligible
            data['formal_pass']=data['formal_pass'] and data['formal_eligible']
            if (original_status!='VALID' or data.get('baseline_formal_eligible') is not True or data.get('comparison',{}).get('status')!='VALID'):
                data.update(status='INVALID',formal_pass=False)
        else:
            rows=data.get('rows',[])
            if len(rows)!=7 or any(r.get('status')!='VALID' for r in rows):data['status']='INVALID'
        (print_console_summary if args.console else print_result)(data)
        return 0 if data.get('status')=='VALID' and data.get('formal_eligible') and (data['kind']=='gpu-solo' or data.get('formal_pass')) else 2
    p=validate_protocol(json.loads(Path(args.config).read_text()))
    mode=args.phase if args.mode=='precheck' else args.mode
    checked=precheck(p,mode);print_precheck(checked)
    out=new_result_dir(args.out,'gpu-'+args.mode);atomic_json(out/'precheck.json',checked)
    print('Evidence : '+str(out),flush=True)
    if checked['status']!='PASS':
        print('[STOP] Preconditions failed. No Job/Deployment was created. Existing queues/scheduler/driver unchanged.',flush=True);return 2
    if args.mode=='precheck':return 0
    if mode=='edge':require_compatible_baseline(p,baseline)
    if not formal_window(args.warmup,args.duration,args.runs):print('[DIAGNOSTIC] Nonstandard W/T/repeats; cannot establish formal KPI.',flush=True)
    rows=[]
    for r in range(args.runs):
        groups=[[a] for a in p['assignments']] if mode=='solo' else [p['assignments']]
        for index,group in enumerate(groups):
            d=out/('run-%d-%d'%(r+1,index+1));print('> '+mode+' run '+str(r+1)+' : '+','.join(a['id'] for a in group),flush=True)
            record=run_trial(copy.deepcopy(p),group,mode,d,args.warmup,args.duration,args.runs)
            record['repeat']=r+1
            if mode=='solo':record['workload_id']=group[0]['id']
            rows.append(record)
            if record['status']!='VALID' or record.get('concurrency')!='PASS' or record.get('performance')!='PASS':
                failed=dict(kind='gpu-'+mode,status='INVALID',rows=rows,reasons=['incomplete_or_invalid_trial'],**metadata(p))
                atomic_json(out/'summary.json',failed);print_console_summary(failed)
                print('Summary : '+str(out/'summary.json'),flush=True);return 2
    if mode=='solo':
        summary=merge_solo_results(rows,p,args.runs,formal_window(args.warmup,args.duration,args.runs))
    else:
        summary={**summarize_repeats(rows,args.runs),**metadata(p), 'kind':'gpu-edge','rows':rows}
        if args.baseline:
            summary['comparison']=compare_baseline(summary,baseline)
            summary['baseline_formal_eligible']=baseline.get('formal_eligible') is True
            if not baseline.get('formal_eligible') or summary['comparison'].get('status')!='VALID':summary['formal_pass']=False;summary['status']='INVALID'
        else:summary.update(status='INVALID',formal_pass=False,reasons=summary.get('reasons',[])+['baseline_required_by_test_method'])
    atomic_json(out/'summary.json',summary)
    print_console_summary(summary)
    print('Summary : '+str(out/'summary.json'),flush=True)
    return 0 if summary.get('status')=='VALID' and (mode=='solo' or summary.get('formal_pass')) else 2


if __name__=='__main__':
    def interrupted(_signum,_frame):raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupted)
    try:raise SystemExit(main())
    except KeyboardInterrupt:print('[STOP] interrupted; owned resources are cleaned by the active trial',file=sys.stderr);raise SystemExit(130)
    except Exception as e:print('[ERROR] '+str(e),file=sys.stderr);raise SystemExit(2)
