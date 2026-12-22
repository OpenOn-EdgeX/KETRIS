import copy,hashlib,unittest
from gpu_util import runner as r


class IdleMpsTests(unittest.TestCase):
    def fixture(self):
        uuid='MIG-11111111-1111-1111-1111-111111111111';generation='abcd1234generation'
        key='keti.re.kr/mig-'+hashlib.sha256(uuid.encode()).hexdigest()[:16]+'-share'
        inventory={'migs':[dict(uuid=uuid,generation=generation,resource_name=key)]}
        records=[dict(pid=123,exe='/usr/bin/nvidia-cuda-mps-server',mig_uuid=uuid,generation=generation,
                      unit='ketris-mps-'+key.split('mig-')[1].split('-')[0]+'-'+generation[:8]+'.service',clients=[])]
        return inventory,records

    def test_only_owned_empty_server_is_idle(self):
        inventory,records=self.fixture()
        self.assertEqual(r.verify_idle_owned_mps([123],records,inventory),records)
        for field,value in [('clients',[999]),('generation','old'),('exe','/usr/bin/python3')]:
            bad=copy.deepcopy(records);bad[0][field]=value
            with self.assertRaises(ValueError):r.verify_idle_owned_mps([123],bad,inventory)
        with self.assertRaises(ValueError):r.verify_idle_owned_mps([123,456],records,inventory)
