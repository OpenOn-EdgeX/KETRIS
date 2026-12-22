import threading
import unittest
from gpu_util.sampling import sample_window


class SamplingTests(unittest.TestCase):
    def test_scrape_jitter_preserves_one_real_sample_per_slot(self):
        now=[0];rows=[];delays=iter([.1,.02,.3,.05])
        def clock():return now[0]
        def wait(seconds):now[0]+=round(seconds*1e9)
        def collect():
            now[0]+=round(next(delays)*1e9)
            return {},{'monotonic_ns':now[0]}
        sample_window(0,4,collect,lambda _,s:rows.append(s),threading.Event(),clock,wait)
        self.assertEqual([s['monotonic_ns']//1_000_000_000 for s in rows],[0,1,2,3])
        self.assertEqual(rows[0]['monotonic_ns'],100_000_000)

    def test_slow_scrape_skips_missed_slots_without_duplicate_catchup(self):
        now=[0];rows=[];delays=iter([2.2,.1,.1])
        def clock():return now[0]
        def wait(seconds):now[0]+=round(seconds*1e9)
        def collect():
            now[0]+=round(next(delays)*1e9)
            return {},{'monotonic_ns':now[0]}
        sample_window(0,5,collect,lambda _,s:rows.append(s),threading.Event(),clock,wait)
        self.assertEqual([s['monotonic_ns']//1_000_000_000 for s in rows],[2,3,4])

    def test_boundary_overrun_keeps_actual_timestamp_and_stops(self):
        now=[0];rows=[]
        def collect():
            now[0]=1_100_000_000
            return {},{'monotonic_ns':now[0]}
        sample_window(0,1,collect,lambda _,s:rows.append(s),threading.Event(),lambda:now[0],lambda _:None)
        self.assertEqual(rows,[{'monotonic_ns':1_100_000_000}])

    def test_cancellation_during_collect_keeps_only_completed_response(self):
        stop=threading.Event();rows=[]
        def collect():
            stop.set()
            return {},{'monotonic_ns':20}
        sample_window(0,5,collect,lambda _,s:rows.append(s),stop,lambda:0,lambda _:None)
        self.assertEqual(rows,[{'monotonic_ns':20}])
