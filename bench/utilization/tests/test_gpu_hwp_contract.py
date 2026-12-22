"""Regressions for the measured HWP workflow, not GPU hardware substitutes."""
import copy
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from gpu_util import runner as m

HERE=Path(__file__).resolve().parents[1]


class HwpReportTests(unittest.TestCase):
    def summary(self,gr):
        row=dict(status='VALID',concurrency='PASS',performance='PASS',formal_eligible=True,gr_mean_pct=gr,sm_mean_pct=40)
        return dict(kind='gpu-edge',status='VALID',formal_pass=gr>60,formal_eligible=True,
                    baseline_formal_eligible=True,comparison={'status':'VALID','relative_pct':100},rows=[row]*3)

    def test_valid_measurement_below_target_stays_valid_in_report(self):
        for gr in (59,60,61):
            with tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'summary.json';path.write_text(json.dumps(self.summary(gr)))
                r=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'report','--result',str(path)],text=True,capture_output=True)
                result=json.loads(r.stdout)
                self.assertEqual(result['status'],'VALID')
                self.assertEqual(result['formal_pass'],gr>60)
                self.assertEqual(r.returncode,0 if gr>60 else 2)

    def test_solo_summary_records_equal_weight_sm_and_gr_means(self):
        p=m.default_protocol();rows=[]
        for repeat in range(1,4):
            for index,a in enumerate(p['assignments']):
                rows.append(dict(workload_id=a['id'],repeat=repeat,status='VALID',concurrency='PASS',performance='PASS',formal_eligible=True,gr_mean_pct=70,sm_mean_pct=10+index))
        result=m.merge_solo_results(rows,p,3,True)
        self.assertEqual(result['gr_mean_pct'],70)
        self.assertEqual(result['sm_mean_pct'],13)

    def test_missing_baseline_is_rejected_before_platform_access(self):
        r=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'edge','--config','/does-not-exist.json'],text=True,capture_output=True)
        self.assertNotEqual(r.returncode,0)
        self.assertIn('baseline',r.stderr.lower())
        self.assertNotIn('CHECK',r.stdout)

    def test_capture_console_keeps_validity_and_target_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'summary.json';path.write_text(json.dumps(self.summary(60)))
            r=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'report','--result',str(path),'--console'],text=True,capture_output=True)
            self.assertEqual(r.returncode,2)
            self.assertIn('Measurement : VALID',r.stdout)
            self.assertIn('Target >60% : FAIL',r.stdout)
            self.assertIn('SM mean',r.stdout)

    def test_report_preserves_original_diagnostic_eligibility(self):
        with tempfile.TemporaryDirectory() as folder:
            data=self.summary(70);data.update(formal_eligible=False,formal_pass=False)
            path=Path(folder)/'summary.json';path.write_text(json.dumps(data))
            r=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'report','--result',str(path)],text=True,capture_output=True)
            result=json.loads(r.stdout)
            self.assertEqual(result['status'],'VALID')
            self.assertFalse(result['formal_eligible'])
            self.assertFalse(result['formal_pass'])
            self.assertEqual(r.returncode,2)


class HwpOrchestrationTests(unittest.TestCase):
    def test_failed_runtime_snapshot_is_preserved_without_replacing_last_valid(self):
        p=m.default_protocol();p['inventory']['migs']=[dict(uuid='MIG-'+str(i)) for i in range(4)]
        parts=[dict(mig_uuid='MIG-'+str(i),manager_state='running',tenants=[]) for i in range(4)]
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder);good=[{'previous':'valid'}]
            (out/'runtime-latest.json').write_text(json.dumps(good))
            with self.assertRaises(ValueError):m.record_runtime_partitions(out,parts,[],p)
            failure=json.loads((out/'runtime-failure.json').read_text())
            self.assertEqual(failure['partitions'],parts)
            self.assertIn('runtime',failure['reason'].lower())
            self.assertEqual(json.loads((out/'runtime-latest.json').read_text()),good)

    def test_runtime_source_identity_requires_feeder_and_binding_modules(self):
        from unittest.mock import patch
        class Kube:
            def __init__(self,value):self.value=value
            def call(self,args):return json.dumps(self.value)
        source={'service.py':'a'*64,'feeder.py':'b'*64,'bindings.py':'c'*64}
        with patch.object(m,'runtime_exec_prefix',return_value=['exec','runtime']):
            self.assertEqual(m.read_runtime_source_hashes(Kube(source),{}),source)
            for bad in ({'service.py':'a'*64},{**source,'feeder.py':'bad'}):
                with self.assertRaises(ValueError):m.read_runtime_source_hashes(Kube(bad),{})

    def test_solo_queue_precheck_accepts_resource_amount_mapping(self):
        cq={'metadata':{'name':'gpu-cq'},'spec':{'resourceGroups':[
            {'coveredResources':['keti.re.kr/lsu'],'flavors':[{'resources':[{'name':'keti.re.kr/lsu','nominalQuota':188}]}]}
        ]}}
        m.check_queue_resources(cq,{'keti.re.kr/lsu':188},'solo')
        with self.assertRaisesRegex(ValueError,'quota'):
            m.check_queue_resources(cq,{'keti.re.kr/lsu':189},'solo')

    def fixtures(self):
        assignments=[{'id':'infer-1'},{'id':'infer-2'}]
        pods=[dict(metadata=dict(uid='pod-'+a['id'],labels={'ketris.re.kr/selfcheck-workload':a['id']})) for a in assignments]
        created=[('deployment','owner-'+a['id'],'dep-'+a['id']) for a in assignments]
        workloads=[dict(metadata=dict(uid='wl-'+a['id'],ownerReferences=[{'uid':'pod-'+a['id']}]),status={'conditions':[{'type':'Admitted','status':'True'}]}) for a in assignments]
        return assignments,pods,created,workloads

    def test_admissions_must_cover_each_identity_exactly_once(self):
        aa,pods,created,workloads=self.fixtures()
        selected=m.validate_admissions(workloads,pods,created,aa,'owner')
        self.assertEqual(len(selected),2)
        for bad in ([workloads[0],copy.deepcopy(workloads[0])],workloads[:1]):
            with self.assertRaises(ValueError):m.validate_admissions(bad,pods,created,aa,'owner')
        foreign=dict(metadata={'uid':'foreign','ownerReferences':[{'uid':'someone-else'}]},status={'conditions':[{'type':'Admitted','status':'True'}]})
        self.assertEqual(len(m.validate_admissions(workloads+[foreign],pods,created,aa,'owner')),2)

    def test_failed_inference_stops_training_even_after_first_success(self):
        aa=[{'id':'infer-1','role':'infer'},{'id':'infer-2','role':'infer'},{'id':'train-1','role':'train'}]
        requests=[{'workload_id':'infer-1','ok':True},{'workload_id':'infer-2','ok':True}]
        self.assertTrue(m.training_may_start(aa,requests,False))
        self.assertFalse(m.training_may_start(aa,requests[:1],False))
        with self.assertRaisesRegex(ValueError,'LOAD_STOPPED'):
            m.training_may_start(aa,requests,True)
        with self.assertRaisesRegex(ValueError,'LOAD_STOPPED'):
            m.training_may_start(aa,requests+[{'workload_id':'infer-1','ok':False}],False)

    def test_scrape_time_is_recorded_after_response_not_before_status_poll(self):
        p=m.default_protocol()
        text='DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="'+p['gpu_uuid']+'"} 0.5\nDCGM_FI_PROF_SM_ACTIVE{UUID="'+p['gpu_uuid']+'"} 0.4\n'
        p['inventory']={'gpu_uuid':p['gpu_uuid'],'total_sm':188,'migs':[{'uuid':p['gpu_uuid'],'sm':188}]}
        order=[]
        def fetch(url,timeout):order.append('response');return text
        def clock():order.append('clock');return 123
        raw,sample=m.collect_counter_sample(p,fetch=fetch,clock=clock)
        self.assertEqual(order,['response','clock'])
        self.assertEqual(sample['monotonic_ns'],123)
        self.assertEqual(raw['monotonic_ns'],123)

    def test_quota_return_requires_every_original_admission_released(self):
        original=[{'metadata':{'uid':'a','name':'a'}},{'metadata':{'uid':'b','name':'b'}}]
        released=[{'metadata':{'uid':'b','name':'b'},'status':{'conditions':[{'type':'Admitted','status':'False'}]}}]
        self.assertEqual(m.validate_admission_release(original,released)['status'],'RELEASED')
        active=copy.deepcopy(released);active[0]['status']['admission']={'clusterQueue':'gpu-cq'}
        with self.assertRaises(ValueError):m.validate_admission_release(original,active)

    def test_reservations_require_unique_external_id_for_each_workload(self):
        aa,pods,_,_=self.fixtures()
        for pod,a in zip(pods,aa):pod['metadata']['labels']['keti.re.kr/workload-id']='external-'+a['id']
        receipts=[{'workload_id':'external-'+a['id'],'state':'RESERVED'} for a in aa]
        self.assertEqual(m.validate_reservations(receipts,pods,aa),{r['workload_id'] for r in receipts})
        duplicate=copy.deepcopy(pods)
        duplicate[1]['metadata']['labels']['keti.re.kr/workload-id']='external-infer-1'
        with self.assertRaisesRegex(ValueError,'DUP_ALLOC'):
            m.validate_reservations(receipts[:1],duplicate,aa)
        with self.assertRaises(ValueError):m.validate_reservations(receipts[:1],pods,aa)
        with self.assertRaises(ValueError):m.validate_reservations([receipts[0],receipts[0]],pods,aa)


class FullStartupContractTests(unittest.TestCase):
    def test_failure_before_final_first_response_prevents_all_training(self):
        from unittest.mock import patch
        import threading
        import uuid
        p=m.default_protocol()
        p['execution_manifest']={'ketris_runtime_sha256':'a'*64}
        p['inventory']['migs']=[dict(uuid='MIG-'+str(i),sm=46,resource_name='keti.re.kr/mig-'+str(i)+'-share',gpu_instance_id=str(i)) for i in range(4)]
        p['start_timeout_s']=3
        first=threading.Barrier(4);failure_seen=threading.Event()
        objects={};created_kinds=[];calls={};call_lock=threading.Lock()

        class Kube:
            def call(self,args,obj=None,**kwargs):
                if args[0]=='create':
                    value=copy.deepcopy(obj);value['metadata']['uid']=uuid.uuid4().hex
                    objects[value['metadata']['name']]=value;created_kinds.append(value['kind'])
                    return json.dumps(value)
                if args[0]=='delete':
                    objects.pop(args[2].rsplit('/',1)[-1],None);return '{}'
                raise AssertionError('unexpected cluster operation: '+str(args))
            def get(self,kind,name=None,namespace=None,extra=()):
                if kind in ('deployment','job'):return objects[name]
                if kind=='pods':
                    return {'items':[dict(metadata=dict(uid='pod-'+name,labels=obj['metadata']['labels']),spec={},
                                          status=dict(podIP=obj['metadata']['labels']['ketris.re.kr/selfcheck-workload']))
                                     for name,obj in objects.items()]}
                raise AssertionError('training/admission must not proceed after failed inference: '+kind)

        def fake_http(url,body=None,timeout=1):
            wid=url.split('/')[2].split(':')[0]
            if url.endswith('/status'):
                a=next(a for a in p['assignments'] if a['id']==wid)
                return json.dumps(dict(ready=True,actual_cuda_uuid='MIG-'+str(a['partition']),runtime_evidence=True))
            if url.endswith('/generate'):
                with call_lock:
                    calls[wid]=calls.get(wid,0)+1;n=calls[wid]
                if n==1:
                    first.wait(timeout=2)
                    if wid=='infer-4':
                        failure_seen.wait(timeout=2)
                        raise OSError('final first response failed before training could start')
                elif n==2 and wid=='infer-1':
                    failure_seen.set()
                    raise OSError('actual transport failure injected at external boundary')
                else:threading.Event().wait(.01)
                return json.dumps(dict(generated_tokens=64))
            raise AssertionError('unexpected HTTP endpoint: '+url)

        with tempfile.TemporaryDirectory() as folder,patch.object(m,'http',fake_http):
            result=m.run_trial(p,p['assignments'],'edge',Path(folder)/'trial',0,1,1,kube=Kube())
            rows=json.loads((Path(folder)/'trial'/'requests.json').read_text())
            self.assertEqual(created_kinds,['Deployment']*4)
            self.assertEqual({r['workload_id'] for r in rows if r['ok']},{'infer-1','infer-2','infer-3'})
            self.assertTrue(any(not r['ok'] for r in rows))
            self.assertEqual(result['status'],'INVALID')
            self.assertTrue(any('LOAD_STOPPED' in reason for reason in result['reasons']))
            self.assertEqual(objects,{})


if __name__=='__main__':unittest.main()
