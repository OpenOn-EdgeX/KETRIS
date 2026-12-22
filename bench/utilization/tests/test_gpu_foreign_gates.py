"""Foreign workload isolation uses actual Kueue owner identities."""
import copy
import unittest
from gpu_util import runner as r


class ForeignGateTests(unittest.TestCase):
    def objects(self):
        pod={'metadata':{'name':'foreign','namespace':'kubeflow','uid':'pod-uid'},
             'status':{'phase':'Pending'},'spec':{'schedulingGates':[{'name':'kueue.x-k8s.io/admission'}],
             'containers':[{'resources':{'requests':{'keti.re.kr/lsu':'240'}}}]}}
        wl={'metadata':{'name':'foreign-wl','uid':'wl-uid','ownerReferences':[{'kind':'Pod','uid':'pod-uid','controller':True}]},
            'spec':{'active':False},'status':{'admission':None,'conditions':[{'type':'QuotaReserved','status':'False'}]}}
        return pod,wl

    def check(self,pod,wl):
        class Kube:
            def get(self,kind,**kwargs):
                return {'items':[pod]} if kind=='pods' else {'items':wl}
        return r.foreign_workload_evidence(Kube())

    def test_inactive_owner_linked_gated_pending_is_preserved(self):
        pod,wl=self.objects();proof=self.check(pod,[wl])
        self.assertEqual(proof['inactive_gated'][0]['pod_uid'],'pod-uid')
        self.assertEqual(proof['inactive_gated'][0]['workload_uid'],'wl-uid')

    def test_active_unproven_or_running_requests_still_block(self):
        for change in ('active','admitted','missing_gate','wrong_owner','running','missing_wl'):
            pod,wl=self.objects()
            if change=='active':wl['spec']['active']=True
            if change=='admitted':wl['status']['admission']={'clusterQueue':'gpu-cq'}
            if change=='missing_gate':pod['spec']['schedulingGates']=[]
            if change=='wrong_owner':wl['metadata']['ownerReferences'][0]['uid']='other'
            if change=='running':pod['status']['phase']='Running'
            with self.subTest(change=change),self.assertRaisesRegex(ValueError,'foreign GPU'):
                self.check(pod,[] if change=='missing_wl' else [wl])

    def test_own_trial_pods_are_excluded_by_exact_owner(self):
        pod,wl=self.objects();pod['status']['phase']='Running';pod['metadata']['labels']={r.OWNER:'trial'}
        class Kube:
            def get(self,*args,**kwargs):return {'items':[pod]}
        self.assertEqual(r.foreign_workload_evidence(Kube(),owner='trial')['inactive_gated'],[])
