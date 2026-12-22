"""A budget domain for one MIG. Charged kernel wall time is not GPU busy time."""
import errno
import logging
import math
import os
import socket
import threading
from .contracts import PartitionStateV1,bounded_int,utc_now

LOG=logging.getLogger('ketris-mig.feeder')
TRANSIENT_SEND_ERRORS={errno.EAGAIN,errno.EWOULDBLOCK,errno.ENOBUFS,errno.EINTR,errno.ETIMEDOUT}

def split_budget(weights,total_us=10000):
    bounded_int(total_us,'total_us',1000000)
    for w in weights.values(): bounded_int(w,'time_weight',1000)
    if not weights: return {}
    denom=sum(weights.values());out={k:total_us*w//denom for k,w in weights.items()}
    order=sorted(weights,key=lambda k:(-(total_us*weights[k]%denom),k))
    for k in order[:total_us-sum(out.values())]: out[k]+=1
    return out

def time_wc_enabled():
    """Work-conserving lending (opt-in). Off unless KETRIS_MIG_TIME_WC=1 on the runtime."""
    return os.environ.get('KETRIS_MIG_TIME_WC','0')=='1'

def send_command(path,command):
    with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as s:
        s.settimeout(.005);s.sendto(command.encode(),path)

class PartitionController:
    def __init__(self,node,entry,sender=send_command,time_wc=None):
        self.node=node;self.entry=entry;self.sender=sender;self.tenants={};self.samples={}
        # Opt-in work-conserving: a tenant whose credit is exhausted may ride while every
        # peer in this MIG still holds unused credit (libbless Exp_158 'peer_idle').
        self.time_wc=time_wc_enabled() if time_wc is None else bool(time_wc)
        self.lock=threading.RLock();self.events=[]

    def reconcile(self,bindings):
        with self.lock:
            wanted={b['allocation_id']:dict(b) for b in bindings if b.get('phase')=='bound'}
            for key,old in self.tenants.items():
                new=wanted.get(key)
                if not new or (new['socket'],new['runtime_generation'])!=(old['socket'],old['runtime_generation']):
                    try: self.sender(old['socket'],'time_credit 0')
                    except OSError: pass
                    self.samples.pop(key,None)
            active={}
            for key,new in wanted.items():
                old=self.tenants.get(key)
                same=old and (new['socket'],new['runtime_generation'])==(old['socket'],old['runtime_generation'])
                if not same:
                    try: self.sender(new['socket'],'time_credit 0')
                    except OSError: continue
                    self.events.append({'kind':'armed','allocation_id':key,'at':utc_now(),'runtime_generation':new['runtime_generation']})
                new.update({k:old.get(k) if same else None for k in ['observed_share','charged_total_us','kernels','credit_us','delivery_misses','last_delivery_error']})
                new['phase']='armed';active[key]=new
            self.tenants=active
            budget=split_budget({k:v['time_weight'] for k,v in active.items()})
            for k,v in active.items():
                v['budget_us']=budget[k];v['configured_share']=budget[k]/10000
            self.events=self.events[-64:]

    def tick(self):
        with self.lock:
            for key,t in list(self.tenants.items()):
                try: self.sender(t['socket'],f'time_add {t["budget_us"]}')
                except OSError as error:
                    transient=isinstance(error,TimeoutError) or error.errno in TRANSIENT_SEND_ERRORS
                    event={'kind':'delivery_missed' if transient else 'delivery_failed',
                           'allocation_id':key,'at':utc_now(),'errno':error.errno,
                           'error_type':type(error).__name__,'command':'time_add',
                           'runtime_generation':t['runtime_generation']}
                    self.events.append(event);self.events=self.events[-64:]
                    if transient:
                        # No datagram was delivered. Skip this grant without accumulating
                        # catch-up credit or discarding a still-bound runtime identity.
                        t['delivery_misses']=(t.get('delivery_misses') or 0)+1
                        t['last_delivery_error']=event
                        count=t['delivery_misses']
                        if count&(count-1)==0:LOG.warning('budget delivery missed allocation=%s errno=%s type=%s count=%s',key,error.errno,type(error).__name__,count)
                    else:
                        LOG.warning('runtime socket failed allocation=%s errno=%s type=%s',key,error.errno,type(error).__name__)
                        t['phase']='failed';self.tenants.pop(key);self.samples.pop(key,None)
            if self.time_wc and len(self.tenants)>1:
                # Refreshed every tick (libbless trusts it for 2 ticks). A peer counts as
                # spare only when its last observed credit is positive; unknown means no.
                for key,t in list(self.tenants.items()):
                    spare=all((p.get('credit_us') or 0)>0 for k,p in self.tenants.items() if k!=key)
                    try: self.sender(t['socket'],'peer_idle %d'%(1 if spare else 0))
                    except OSError: pass

    def observe(self,key,total,kernels,at,credit=None):
        with self.lock:
            if key not in self.tenants: return
            old=self.samples.get(key);delta=None
            if old and 0<at-old[2]<=30 and total>=old[0] and kernels>=old[1]: delta=total-old[0]
            self.samples[key]=(total,kernels,at,delta)
            self.tenants[key].update(charged_total_us=total,kernels=kernels,credit_us=credit)
            samples=[self.samples.get(k) for k in self.tenants]
            complete=all(s and s[3] is not None for s in samples)
            denom=sum(s[3] for s in samples) if complete else 0
            coherent=complete and max(s[2] for s in samples)-min(s[2] for s in samples)<.5
            for k,t in self.tenants.items():
                t['observed_share']=self.samples[k][3]/denom if coherent and denom>0 else None
                t['observation_quality']='observed' if t['observed_share'] is not None else 'unavailable'

    def export_state(self):
        with self.lock:
            return PartitionStateV1(self.node,self.entry.gpu_uuid,self.entry.mig_uuid,self.entry.generation,self.entry.to_dict(),
                'running',self.entry.mig_uuid+':'+self.entry.generation,[dict(t) for t in self.tenants.values()],list(self.events))
