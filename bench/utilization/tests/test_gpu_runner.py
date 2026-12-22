import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest
import tempfile
import time

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))

class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.m=__import__('gpu_util.runner',fromlist=['runner'])
        self.p=self.m.default_protocol()
        self.p['inventory']={'gpu_uuid':self.p['gpu_uuid'],'total_sm':188,'migs':[{'uuid':'MIG-'+str(i),'sm':46,'resource_name':'keti.re.kr/mig-'+str(i)+'-share','gpu_instance_id':str(i)} for i in range(4)]}

    def test_protocol_rejects_duplicate_workload_ids(self):
        self.p['assignments'][1]['id']=self.p['assignments'][0]['id']
        with self.assertRaises(ValueError):self.m.validate_protocol(self.p)

    def test_protocol_rejects_non_gpu_or_missing_steps(self):
        self.p['assignments'][0]['role']='npu'
        with self.assertRaises(ValueError):self.m.validate_protocol(self.p)

    def test_edge_uses_exact_custom_resource_and_explicit_queue(self):
        a=self.p['assignments'][0]
        x=self.m.build_workload_manifest(self.p,a,'trial-abc','edge','/tmp/results/trial-abc')
        self.assertEqual(x['kind'],'Job')
        pod=x['spec']['template']
        self.assertEqual(pod['metadata']['labels']['kueue.x-k8s.io/queue-name'],'gpu-lq')
        self.assertEqual(pod['spec']['containers'][0]['resources']['limits']['keti.re.kr/mig-0-share'],50)
        self.assertEqual(pod['metadata']['annotations']['ketris.re.kr/time-weight'],'3')
        self.assertEqual(pod['metadata']['annotations']['ketris.re.kr/mig-uuid'],'MIG-0')
        self.assertNotIn('nodeName',pod['spec'])

    def test_infer_is_deployment_no_restart_on_training(self):
        a=self.p['assignments'][3]
        x=self.m.build_workload_manifest(self.p,a,'trial-abc','edge','/tmp/results/trial-abc')
        self.assertEqual(x['kind'],'Deployment')
        self.assertEqual(x['spec']['replicas'],1)
        self.assertEqual(x['spec']['template']['spec']['restartPolicy'],'Always')

    def test_cpu_math_threads_fixed_equally_in_solo_and_edge(self):
        for mode in ('solo','edge'):
            manifest=self.m.build_workload_manifest(self.p,self.p['assignments'][0],'trial-abc',mode,'/tmp/evidence')
            env={row['name']:row['value'] for row in manifest['spec']['template']['spec']['containers'][0]['env']}
            for key in ('OMP_NUM_THREADS','MKL_NUM_THREADS','OPENBLAS_NUM_THREADS'):
                self.assertEqual(env[key],'1')

    def test_ownership_never_deletes_foreign_or_replaced_resource(self):
        own={'metadata':{'uid':'uid-a','labels':{'ketris.re.kr/selfcheck-owner':'trial-a'}}}
        self.assertTrue(self.m.is_owned(own,'trial-a','uid-a'))
        self.assertFalse(self.m.is_owned(own,'trial-a','uid-b'))
        self.assertFalse(self.m.is_owned(own,'trial-b','uid-a'))

    def test_stale_progress_and_restarts_are_not_running_pass(self):
        x=self.m.assess_state({'phase':'training','step':4,'ready':True,'last_progress_monotonic_ns':0,'error_count':0},'train',100_000_000_000,0)
        self.assertFalse(x['ok']); self.assertIn('PROGRESS_STALE',x['reasons'])
        x=self.m.assess_state({'phase':'serving','completed_requests':5,'ready':True,'last_progress_monotonic_ns':100_000_000_000,'error_count':0},'infer',100_000_000_000,1)
        self.assertIn('RESTART',x['reasons'])

    def test_parent_gpu_label_is_resolved_by_current_gi_not_arbitrarily(self):
        rows=[{'field_id':1001,'value':.8,'uuid':None,'gpu_uuid':self.p['gpu_uuid'],'gpu_instance_id':'2'},
              {'field_id':1002,'value':.5,'uuid':'MIG-2','gpu_uuid':None,'gpu_instance_id':None}]
        r=self.m.resolve_counters(rows,self.p['inventory'])
        self.assertEqual(r['MIG-2'],{'gr':.8,'sm':.5})
        with self.assertRaises(ValueError):self.m.resolve_counters(rows+rows[:1],self.p['inventory'])

    def test_nonstandard_window_is_diagnostic(self):
        self.assertFalse(self.m.formal_window(1,10,3))
        self.assertTrue(self.m.formal_window(120,600,3))

    def test_stale_explicit_counter_timestamp_is_rejected(self):
        rows=[{'field_id':1001,'value':.8,'uuid':'MIG-2','timestamp_ms':1}]
        with self.assertRaises(ValueError):self.m.resolve_counters(rows,self.p['inventory'],wall_time_ms=100000)

    def test_report_cannot_accept_legacy_or_diagnostic_summary_as_formal_pass(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'summary.json'
            path.write_text(json.dumps(dict(kind='gpu-edge',status='VALID',formal_pass=True,formal_eligible=False,rows=[])))
            p=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'report','--result',str(path)],capture_output=True,text=True)
            self.assertEqual(p.returncode,2)
            self.assertIn('false',p.stdout)

    def test_runtime_partition_state_cannot_substitute_wrong_weight_or_peer(self):
        plans=[]
        for index,mig in enumerate(self.p['inventory']['migs']):
            tenants=[]
            for a in self.p['assignments']:
                if a['partition']==index:
                    tenants.append(dict(pod_uid=a['id'],time_weight=a['time_weight'],space_percent=a['space_percent'],budget_us=7500 if a['role']=='train' else 2500 if index<3 else 10000,actual_cuda_uuid=mig['uuid']))
            plans.append(dict(mig_uuid=mig['uuid'],manager_state='running',tenants=tenants))
        pods=[dict(metadata=dict(uid=a['id'],labels={'ketris.re.kr/selfcheck-workload':a['id']})) for a in self.p['assignments']]
        self.m.validate_runtime_partitions(plans,pods,self.p)
        plans[0]['tenants'][0]['budget_us']=10000
        with self.assertRaises(ValueError):self.m.validate_runtime_partitions(plans,pods,self.p)

    def test_script_unknown_option_cannot_start_workload(self):
        p=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'precheck','--unknown'],capture_output=True,text=True)
        self.assertNotEqual(p.returncode,0)
        self.assertIn('unrecognized',p.stderr)

    def test_empty_live_inventory_still_reports_actual_queue_missing_mig_quota(self):
        cq={'metadata':{'name':'gpu-cq'},'spec':{'resourceGroups':[{'coveredResources':['cpu','memory','keti.re.kr/lsu']}]}}
        with self.assertRaisesRegex(ValueError,'no MIG-share quota'):
            self.m.check_queue_resources(cq,set(),'edge')

    def test_report_preserves_baseline_rejection_with_three_valid_edge_rows(self):
        row=dict(status='VALID',concurrency='PASS',performance='PASS',formal_eligible=True,gr_mean_pct=80,sm_mean_pct=50)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'result.json'
            path.write_text(json.dumps(dict(kind='gpu-edge',status='INVALID',formal_pass=False,formal_eligible=True,comparison={'status':'VALID'},baseline_formal_eligible=False,rows=[row]*3)))
            r=subprocess.run(['bash',str(HERE/'02_Util_Measure.sh'),'report','--result',str(path)],text=True,capture_output=True)
            self.assertEqual(r.returncode,2)
            self.assertFalse(json.loads(r.stdout)['formal_pass'])

    def test_counter_integrity_errors_are_not_tolerated_missing_scrapes(self):
        def duplicate(_url,timeout=1):
            return 'DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="MIG-2"} 0.8\n'*2
        with self.assertRaises(ValueError):self.m.collect_counter_sample(self.p,1,fetch=duplicate)
        def unavailable(_url,timeout=1):raise OSError('temporary transport outage')
        raw,sample=self.m.collect_counter_sample(self.p,1,fetch=unavailable)
        self.assertEqual(sample['values'],{})
        self.assertIn('transport_error',raw)

    def test_progress_completed_during_polling_uses_post_poll_clock(self):
        old_stamp=time.monotonic_ns();time.sleep(.001)
        state=dict(ready=True,step=1,last_progress_monotonic_ns=time.monotonic_ns(),phase='training',error_count=0)
        self.assertGreater(state['last_progress_monotonic_ns'],old_stamp)
        self.assertTrue(self.m.assess_fetched_state(state,'train',0)['ok'])

    def test_solo_slo_failure_never_becomes_usable_baseline(self):
        rows=[]
        for repeat in range(1,4):
            for a in self.p['assignments']:
                rows.append(dict(workload_id=a['id'],repeat=repeat,status='VALID',concurrency='PASS',performance='FAIL',formal_eligible=True,gr_mean_pct=80,sm_mean_pct=50))
        summary=self.m.merge_solo_results(rows,self.p,3,True)
        self.assertEqual(summary['status'],'INVALID')
        self.assertFalse(summary['formal_eligible'])

    def test_released_receipts_must_match_original_ids_exactly(self):
        with self.assertRaises(ValueError):self.m.validate_released([dict(workload_id='unrelated',state='RELEASED')],{'original'})
        self.m.validate_released([dict(workload_id='original',state='RELEASED')],{'original'})

    def test_execution_package_or_image_revision_changes_baseline_signature(self):
        original=self.m.workload_signature(self.p)
        p=copy.deepcopy(self.p);p['image']='different-image'
        self.assertNotEqual(original,self.m.workload_signature(p))
        p=copy.deepcopy(self.p);p['execution_manifest']={'package_hash':'changed'}
        self.assertNotEqual(original,self.m.workload_signature(p))

    def test_covered_resource_with_zero_quota_does_not_pass(self):
        key='keti.re.kr/mig-a-share'
        cq={'metadata':{'name':'gpu-cq'},'spec':{'resourceGroups':[{'coveredResources':[key],'flavors':[{'name':'gpu','resources':[{'name':key,'nominalQuota':0}]}]}]}}
        with self.assertRaisesRegex(ValueError,'quota'):
            self.m.check_queue_resources(cq,{key},'edge')

if __name__=='__main__':unittest.main()

class ImageAuthorityTests(unittest.TestCase):
    def test_node_tag_without_digest_is_not_image_absence(self):
        from gpu_util.runner import verify_image_cache
        import hashlib
        manifest=json.dumps({'schemaVersion':2,'config':{'digest':'sha256:'+'a'*64}})
        sha='sha256:'+hashlib.sha256(manifest.encode()).hexdigest()
        listing='REF TYPE DIGEST SIZE PLATFORMS LABELS\nexample:qwen application/vnd.docker.distribution.manifest.v2+json '+sha+' 205.6MiB linux/amd64 -\n'
        check='REF TYPE DIGEST STATUS SIZE UNPACKED\nexample:qwen application/vnd.docker.distribution.manifest.v2+json '+sha+' complete (5/5) 205.6MiB/205.6MiB true\n'
        result=verify_image_cache('example:qwen',listing,manifest,check)
        self.assertEqual(result['manifest_digest'],sha)
        self.assertEqual(result['config_digest'],'sha256:'+'a'*64)
        self.assertTrue(result['unpacked'])

    def test_corrupt_or_incomplete_cached_image_is_not_pass(self):
        from gpu_util.runner import verify_image_cache
        import hashlib
        manifest='{}';sha='sha256:'+hashlib.sha256(manifest.encode()).hexdigest()
        listing='example:qwen type '+sha+' size linux/amd64 -'
        with self.assertRaises(ValueError):verify_image_cache('example:qwen',listing,manifest+' ',listing+' complete true')
        with self.assertRaises(ValueError):verify_image_cache('example:qwen',listing,manifest,listing+' incomplete false')

class DcgmConfigurationTests(unittest.TestCase):
    def test_short_equals_interval_overrides_environment(self):
        from gpu_util.runner import inspect_dcgm_settings
        state=inspect_dcgm_settings({'Config':{'Env':['DCGM_EXPORTER_INTERVAL=1000']},'Args':['-c=30000']},'')
        self.assertEqual(state['collection_interval_ms'],30000)

    def test_default_thirty_second_collection_cannot_be_called_one_second_data(self):
        from gpu_util.runner import inspect_dcgm_settings
        state=inspect_dcgm_settings({'Config':{'Env':[]},'Args':[]},'DCGM_FI_PROF_GR_ENGINE_ACTIVE, gauge, active\n# DCGM_FI_PROF_SM_ACTIVE, gauge, sm\n')
        self.assertEqual(state['collection_interval_ms'],30000)
        self.assertEqual(state['profiling_fields'],[1001])

    def test_explicit_interval_and_both_fields_are_observable(self):
        from gpu_util.runner import inspect_dcgm_settings
        state=inspect_dcgm_settings({'Config':{'Env':['DCGM_EXPORTER_INTERVAL=30000']},'Args':['-c','1000']},'DCGM_FI_PROF_GR_ENGINE_ACTIVE, gauge, active\nDCGM_FI_PROF_SM_ACTIVE, gauge, sm\n')
        self.assertEqual(state['collection_interval_ms'],1000)
        self.assertEqual(state['profiling_fields'],[1001,1002])

class NodeAndEndpointEvidenceTests(unittest.TestCase):
    def test_exporter_binding_must_match_host_port_and_address(self):
        from gpu_util.runner import matching_host_bindings
        def container(host,port):return {'NetworkSettings':{'Ports':{'9400/tcp':[{'HostIp':host,'HostPort':port}]}}}
        self.assertEqual(matching_host_bindings(container('0.0.0.0','19400'),'http://127.0.0.1:9400/metrics'),[])
        self.assertEqual(matching_host_bindings(container('127.0.0.2','9400'),'http://127.0.0.1:9400/metrics'),[])
        self.assertEqual(len(matching_host_bindings(container('0.0.0.0','9400'),'http://127.0.0.1:9400/metrics')),1)

    def test_node_runtime_evidence_cannot_be_taken_from_another_node(self):
        from gpu_util.runner import select_runtime_pod
        def pod(name,node):return {'metadata':{'name':name,'ownerReferences':[{'uid':'owner'}]},'spec':{'nodeName':node},'status':{'phase':'Running'}}
        pods=[pod('wrong','other'),pod('correct','node-1')]
        self.assertEqual(select_runtime_pod(pods,'node-1','owner'),'correct')
        with self.assertRaises(ValueError):select_runtime_pod(pods,'unknown','owner')
        with self.assertRaises(ValueError):select_runtime_pod(pods,'node-1','different-owner')
