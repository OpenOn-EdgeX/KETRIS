import errno
import unittest
from ketris_mig.feeder import PartitionController, split_budget
from ketris_mig.inventory import MigInventoryEntry

M='MIG-5ffbbadf-e256-59fa-a186-40452bbfdfcf'
G='GPU-895722c8-b706-27ae-018d-c43e405e6c35'

class FeederTests(unittest.TestCase):
    def test_exact_split_and_invalid_weights(self):
        self.assertEqual(split_budget({'A':3,'B':1}),{'A':7500,'B':2500})
        self.assertEqual(sum(split_budget({'A':1,'B':1,'C':1}).values()),10000)
        for w in [0,-1,True,1.5,float('nan')]:
            with self.assertRaises(ValueError): split_budget({'A':w})

    def make(self,m=M):
        calls=[]
        entry=MigInventoryEntry(G,0,m,1,0,'1g.24gb',24000,46,'generation')
        return PartitionController('node',entry,lambda s,c:calls.append((s,c))),calls

    def tenant(self,**kw):
        return dict(allocation_id='A',socket='/tmp/a.sock',runtime_generation='pid1',
                    phase='bound',time_weight=3,space_percent=50,pod_uid='uid',container='w',**kw)

    def test_arm_zero_credit_and_isolate_domains(self):
        a,ca=self.make();b,cb=self.make(M.replace('5ffbbadf','6ffbbadf'))
        a.reconcile([self.tenant()]);b.reconcile([self.tenant()])
        self.assertEqual(ca[0][1],'time_credit 0')
        a.tick();self.assertEqual(ca[-1][1],'time_add 10000')
        self.assertEqual(len(cb),1)
        a.reconcile([]);self.assertEqual(ca[-1][1],'time_credit 0')
        n=len(ca);a.tick();self.assertEqual(len(ca),n)

    def test_unbound_no_credit_and_pid_generation_resets(self):
        a,c=self.make();t=self.tenant();t['phase']='allocated'
        a.reconcile([t]);a.tick();self.assertEqual(c,[])
        t['phase']='bound';a.reconcile([t]);a.tick()
        t['runtime_generation']='pid2';a.reconcile([t])
        self.assertEqual(c[-1][1],'time_credit 0')

    def test_counter_reset_partial_and_interval(self):
        a,c=self.make();a.reconcile([self.tenant()])
        a.observe('A',100,2,1);self.assertIsNone(a.tenants['A']['observed_share'])
        a.observe('A',110,3,2);self.assertEqual(a.tenants['A']['observed_share'],1.0)
        a.observe('A',1,1,3);self.assertIsNone(a.tenants['A']['observed_share'])
        a.observe('A',12,2,40);self.assertIsNone(a.tenants['A']['observed_share'])
        state=a.export_state().to_dict()
        self.assertEqual(state['mig_uuid'],M)
        self.assertEqual(state['tenants'][0]['configured_share'],1.0)

    def test_verified_cuda_sm_survives_arm_and_reconcile(self):
        a,c=self.make();t=self.tenant(reported_sm_count=22)
        a.reconcile([t]);self.assertEqual(a.export_state().tenants[0]['reported_sm_count'],22)
        a.reconcile([t]);self.assertEqual(a.export_state().tenants[0]['reported_sm_count'],22)

    def test_transient_delivery_miss_keeps_binding_and_never_catches_up_credit(self):
        for error in (TimeoutError('send timed out'), BlockingIOError(errno.EAGAIN,'queue full')):
            with self.subTest(error=type(error).__name__):
                controller,calls=self.make();controller.reconcile([self.tenant()])
                original=controller.sender
                def delayed(socket,command):
                    if command.startswith('time_add '):raise error
                    original(socket,command)
                controller.sender=delayed;controller.tick()
                self.assertIn('A',controller.tenants)
                self.assertEqual(controller.tenants['A']['runtime_generation'],'pid1')
                self.assertEqual(controller.tenants['A']['delivery_misses'],1)
                self.assertEqual(controller.events[-1]['kind'],'delivery_missed')
                controller.sender=original;controller.tick()
                self.assertEqual(calls[-1][1],'time_add 10000')
                self.assertEqual(sum(c=='time_credit 0' for _,c in calls),1)
                controller.reconcile([self.tenant()])
                self.assertEqual(controller.tenants['A']['delivery_misses'],1)
                self.assertEqual(sum(e['kind']=='armed' for e in controller.events),1)

    def test_missing_socket_still_disarms_and_records_reason(self):
        controller,calls=self.make();controller.reconcile([self.tenant()])
        def missing(socket,command):raise FileNotFoundError(errno.ENOENT,'socket removed')
        controller.sender=missing;controller.tick()
        self.assertNotIn('A',controller.tenants)
        self.assertEqual(controller.events[-1]['kind'],'delivery_failed')
        self.assertEqual(controller.events[-1]['errno'],errno.ENOENT)


class TimeWcTests(unittest.TestCase):
    def make(self,wc):
        calls=[]
        entry=MigInventoryEntry(G,0,M,1,0,'1g.24gb',24000,46,'generation')
        return PartitionController('node',entry,lambda s,c:calls.append((s,c)),time_wc=wc),calls

    def two(self):
        base=dict(phase='bound',space_percent=50,pod_uid='uid',container='w')
        return [dict(allocation_id='T',socket='/t',runtime_generation='g1',time_weight=3,**base),
                dict(allocation_id='I',socket='/i',runtime_generation='g2',time_weight=1,**base)]

    def test_default_off_sends_no_peer_signal(self):
        c,calls=self.make(None);c.reconcile(self.two());c.tick()
        self.assertFalse(any(cmd.startswith('peer_idle') for _,cmd in calls))

    def test_peer_spare_only_when_peer_credit_positive(self):
        c,calls=self.make(True);c.reconcile(self.two())
        c.tick()   # credit unknown -> no lending
        self.assertIn(('/i','peer_idle 0'),calls);self.assertIn(('/t','peer_idle 0'),calls)
        c.observe('T',100,1,1.0,credit=500);c.observe('I',10,1,1.0,credit=-200);calls.clear();c.tick()
        self.assertIn(('/i','peer_idle 1'),calls)   # train has unused credit -> infer may ride
        self.assertIn(('/t','peer_idle 0'),calls)   # infer is in deficit -> no lending to train

    def test_single_tenant_gets_no_signal(self):
        c,calls=self.make(True);c.reconcile(self.two()[:1]);c.tick()
        self.assertFalse(any(cmd.startswith('peer_idle') for _,cmd in calls))

