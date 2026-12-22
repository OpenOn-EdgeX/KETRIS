import copy
import unittest
from gpu_util import runner as r


class SchedulerEvidenceTests(unittest.TestCase):
    def fixtures(self):
        p=r.default_protocol();a=p['assignments'][0];uuid='MIG-11111111-1111-1111-1111-111111111111'
        p['inventory']['migs']=[dict(uuid=uuid,sm=46,resource_name='keti.re.kr/mig-test-share',generation='g1')]
        pods=[{'metadata':{'labels':{'ketris.re.kr/selfcheck-workload':a['id'],'keti.re.kr/workload-id':'external-1'}}}]
        admissions=[{'metadata':{'uid':'admitted-uid'}}]
        decision={'decision_id':'d1','decision':'APPROVED','kueue_uid':'admitted-uid','workload_id':'external-1',
            'plan':{'node_name':p['node'],'resource':'keti.re.kr/mig-test-share','partition_id':uuid,'generation':'g1','amount':50},
            'resource_pool':{'state':'RESERVED','result_code':0}}
        server={'decision_id':'d1','node':p['node'],'partition_id':uuid,'generation':'g1','resource_key':'keti.re.kr/mig-test-share',
            'amount':50,'workload_id':'external-1','state':'RESERVED'}
        return p,[a],pods,admissions,[decision],{uuid:{'records':[server]}}

    def test_actual_scheduler_and_server_records_must_agree(self):
        p,aa,pods,admissions,dd,states=self.fixtures()
        proof=r.validate_scheduler_reservations(p,aa,pods,admissions,dd,states,'RESERVED')
        self.assertEqual(proof[0]['decision_id'],'d1')
        for change in ('wrong_uid','wrong_partition','server_amount','server_state','failed_rpc'):
            p,aa,pods,admissions,dd,states=self.fixtures();uuid=p['inventory']['migs'][0]['uuid']
            if change=='wrong_uid':dd[0]['kueue_uid']='unrelated'
            if change=='wrong_partition':dd[0]['plan']['partition_id']='other'
            if change=='server_amount':states[uuid]['records'][0]['amount']=49
            if change=='server_state':states[uuid]['records'][0]['state']='RELEASED'
            if change=='failed_rpc':dd[0]['resource_pool']['state']='RESERVED_ERROR'
            with self.subTest(change=change),self.assertRaises(ValueError):
                r.validate_scheduler_reservations(p,aa,pods,admissions,dd,states,'RESERVED')

    def test_release_requires_explicit_success_and_same_decision(self):
        p,aa,pods,admissions,dd,states=self.fixtures();uuid=p['inventory']['migs'][0]['uuid']
        dd[0]['resource_pool'].update(state='RELEASED',released={'state':'RELEASED_FAILED','result_code':1})
        states[uuid]['records'][0]['state']='RELEASED'
        with self.assertRaises(ValueError):r.validate_scheduler_reservations(p,aa,pods,admissions,dd,states,'RELEASED')
        dd[0]['resource_pool']['released']={'state':'RELEASED','result_code':0}
        self.assertEqual(r.validate_scheduler_reservations(p,aa,pods,admissions,dd,states,'RELEASED')[0]['state'],'RELEASED')

    def test_queue_owner_and_pod_receive_distinct_actual_workload_ids(self):
        p=r.default_protocol()
        manifests=[r.build_workload_manifest(p,a,'actual-trial','solo','/tmp/out') for a in p['assignments'][:2]]
        ids=[]
        for obj in manifests:
            wid=obj['metadata']['labels'].get('keti.re.kr/workload-id')
            self.assertTrue(wid)
            self.assertEqual(wid,obj['spec']['template']['metadata']['labels']['keti.re.kr/workload-id'])
            ids.append(wid)
        self.assertEqual(len(set(ids)),2)
