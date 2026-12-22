"""Scheduling regressions using real GateCore; no device or inference is involved."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime/npu_proxy'))
import gate_core


class Simulation:
    """Clients keep depth four; stopped clients drain their existing requests."""
    def __init__(self, weights=None):
        self.now_us = 0
        self.next_tick = 100_000
        self.weights = weights or {'A': .7, 'B': .3}
        self.gate = gate_core.GateCore(self.execute, clock=lambda: self.now_us / 1e6)
        for name in self.weights:
            self.register(name)
        self.feed()

    def register(self, name):
        self.gate.register(name)
        self.gate.cmd(name, 'time_mode', 1)

    def feed(self):
        self.gate.configure_weights({name: round(300_000 * weight)
                                     for name, weight in self.weights.items()
                                     if name in self.gate.tenants()})
        for name, weight in self.weights.items():
            if name in self.gate.tenants():
                self.gate.cmd(name, 'time_add', round(300_000 * weight))

    def execute(self, request):
        end = self.now_us + 20_000
        while self.next_tick <= end:
            self.now_us = self.next_tick
            self.next_tick += 100_000
            self.feed()
        self.now_us = end

    def run(self, seconds, active=('A', 'B')):
        end = self.now_us + round(seconds * 1e6)
        while self.now_us < end:
            for name in active:
                for _ in range(4 - self.gate.stats()[name]['queue']):
                    self.gate.submit(name, {})
            if self.gate.step() is None:
                raise AssertionError('work-conserving gate stalled with ready clients')

    def share(self, seconds=3, active=('A', 'B')):
        before = self.gate.stats()
        self.run(seconds, active)
        after = self.gate.stats()
        delta = {n: after[n]['charged_us'] - before[n]['charged_us'] for n in after}
        return delta['A'] / sum(delta.values())


class CreditSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.cap = patch.object(gate_core, 'CREDIT_CAP_US', 1_000_000)
        self.cap.start()
        self.addCleanup(self.cap.stop)

    def test_clipped_stock_does_not_erase_fixed_scheduling_weights(self):
        for a_weight in (.7, .5, .3):
            with self.subTest(a_weight=a_weight):
                sim = Simulation({'A': a_weight, 'B': 1 - a_weight})
                sim.run(8)
                self.assertAlmostEqual(sim.share(8), a_weight, delta=.025)
                for row in sim.gate.stats().values():
                    self.assertLessEqual(row['credit_us'], 1_000_000)
                    self.assertLess(row['granted_us'], 300_000 * min(a_weight, 1-a_weight) * 160)

    def test_return_has_no_entitlement_or_repayment_from_either_solo_direction(self):
        for solo in ('A', 'B'):
            for idle_seconds in (5, 15, 30):
                with self.subTest(solo=solo, idle_seconds=idle_seconds):
                    sim = Simulation()
                    sim.run(4)
                    sim.run(idle_seconds, active=(solo,))
                    peer = 'B' if solo == 'A' else 'A'
                    self.assertEqual(sim.gate.stats()[peer]['queue'], 0)
                    self.assertAlmostEqual(sim.share(), .7, delta=.04)

    def test_late_registration_and_repeated_client_churn_do_not_reset_fairness(self):
        sim = Simulation({'A': .3, 'B': .7})
        sim.gate.unregister('B')
        sim.run(15, active=('A',))
        sim.register('B')
        sim.feed()
        self.assertAlmostEqual(sim.share(), .3, delta=.04)
        for solo in ('A', 'B', 'A', 'B'):
            sim.run(.4, active=(solo,))
            self.assertAlmostEqual(sim.share(2), .3, delta=.04)

    def test_new_nominal_weight_applies_without_lifetime_history_repayment(self):
        sim = Simulation()
        sim.run(10)
        sim.weights = {'A': .3, 'B': .7}
        sim.feed()
        self.assertAlmostEqual(sim.share(4), .3, delta=.03)

    def test_default_unlimited_service_does_not_create_first_weight_repayment(self):
        sim = Simulation()
        sim.gate = gate_core.GateCore(sim.execute, clock=lambda: sim.now_us / 1e6)
        for name in ('A', 'B'):
            sim.gate.register(name)  # Initially unlimited with no configured policy.
            for _ in range(4):
                sim.gate.submit(name, {})
        self.assertEqual(sim.gate.step()[0], 'A')
        for name in ('A', 'B'):
            sim.gate.cmd(name, 'time_mode', 1)
        sim.feed()
        self.assertAlmostEqual(sim.share(10), .7, delta=.03)

    def test_common_nominal_weight_rescaling_preserves_scheduling_share(self):
        sim = Simulation()
        sim.run(10.02)  # Leave a normal one-request service difference at the boundary.
        sim.weights = {'A': 7000, 'B': 3000}  # Same 70:30, 10,000x common scale.
        sim.feed()
        self.assertAlmostEqual(sim.share(4), .7, delta=.03)

    def test_negative_credit_debt_and_extra_accounting_remain_separate(self):
        clock = [0.0]
        def execute(request):
            clock[0] += .2
        gate = gate_core.GateCore(execute, clock=lambda: clock[0])
        gate.register('A'); gate.cmd('A', 'time_mode', 1)
        gate.cmd('A', 'time_add', 10_000)
        gate.submit('A', {}); gate.submit('A', {})
        gate.step()
        before = gate.stats()['A']
        self.assertEqual(before['credit_us'], -190_000)
        gate.step()
        after = gate.stats()['A']
        self.assertEqual(after['credit_us'], -190_000)
        self.assertEqual(after['charged_us'], 200_000)
        self.assertEqual(after['charged_extra_us'], 200_000)
        self.assertEqual(after['done_extra'], 1)
        self.assertEqual(after.get('virtual_service'), before.get('virtual_service'))

    def test_queue_empty_with_two_running_threads_remains_inflight(self):
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()
        clock = [0.0]
        errors = []
        def execute(request):
            entered[request].set()
            if not release.wait(2):
                raise RuntimeError('test did not release runner')
        gate = gate_core.GateCore(execute, clock=lambda: clock[0])
        gate.register('A'); gate.cmd('A', 'time_mode', 1)
        gate.cmd('A', 'time_add', 210_000)
        gate.configure_weights({'A': 210_000})
        def worker():
            try:
                gate.step()
            except BaseException as exc:
                errors.append(exc)
        threads = []
        try:
            for request in (0, 1):
                gate.submit('A', request)
                thread = threading.Thread(target=worker)
                threads.append(thread); thread.start()
                self.assertTrue(entered[request].wait(1))
            for _ in range(20):
                gate.cmd('A', 'time_add', 210_000)
            row = gate.stats()['A']
            self.assertEqual(row['queue'], 0)
            self.assertEqual(row.get('inflight'), 2)
            self.assertEqual(row.get('scheduling_weight_us'), 210_000)
        finally:
            clock[0] = .2
            release.set()
            for thread in threads:
                thread.join(2)
        self.assertFalse(errors)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(gate.stats()['A'].get('inflight'), 0)
        self.assertEqual(gate.stats()['A']['done'], 2)

    def test_credit_refill_interleaving_cannot_change_explicit_target_weights(self):
        sim = Simulation()
        sim.run(4)
        before = sim.gate.stats()
        sim.gate.cmd('A', 'time_add', 2_100_000_000)
        sim.gate.step()  # A worker can run between the two feeder commands.
        sim.gate.cmd('B', 'time_add', 900_000_000)
        self.assertEqual(sim.gate.stats()['A']['scheduling_weight_us'], 210_000)
        self.assertEqual(sim.gate.stats()['B']['scheduling_weight_us'], 90_000)
        self.assertAlmostEqual(sim.share(4), .7, delta=.03)

    def test_invalid_weight_policy_is_rejected_atomically(self):
        sim = Simulation()
        for weights in ({'A': 1, 'B': 0}, {'A': -1}, {'A': float('nan')},
                        {'A': float('inf')}, {}):
            with self.subTest(weights=weights):
                with self.assertRaises(ValueError):
                    sim.gate.configure_weights(weights)
                self.assertEqual(sim.gate.stats()['A']['scheduling_weight_us'], 210_000)
                self.assertEqual(sim.gate.stats()['B']['scheduling_weight_us'], 90_000)

    def test_failed_run_releases_inflight_without_successful_charge(self):
        def fail(request):
            raise ValueError('runner failed')
        for credit in (0, 100_000):
            with self.subTest(credit=credit):
                gate = gate_core.GateCore(fail, clock=lambda: 0)
                gate.register('A'); gate.cmd('A', 'time_mode', 1)
                gate.cmd('A', 'time_add', credit)
                gate.submit('A', {})
                with self.assertRaisesRegex(ValueError, 'runner failed'):
                    gate.step()
                row = gate.stats()['A']
                self.assertEqual(row.get('inflight'), 0)
                self.assertEqual((row['done'], row['done_extra']), (0, 0))
                self.assertEqual((row['charged_us'], row['charged_extra_us']), (0, 0))
                self.assertEqual(row['credit_us'], credit)


if __name__ == '__main__':
    unittest.main()
