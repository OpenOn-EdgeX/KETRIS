"""NPU request scheduling and real elapsed-time credit accounting.

An atomic configure_weights policy provides relative scheduling weights. Credit stock is
capped, while weighted virtual service determines dispatch order independently
of grant clipping. Accepted lifetime granted_us remains an accounting counter.

Only credited generation time advances scheduling service; work-conserving
borrowed time is reported separately and creates no repayment debt. A truly
idle returning tenant joins the monotonic active-service frontier, preventing
idle grants from buying priority. Queue-empty executing requests remain active.

GATE_LEGACY_REPAY=1 preserves the historical nominal-grant/repayment policy for
explicit comparison. This module does not preempt an executing NPU request.
"""
import os
import math
import threading
import time
from collections import deque

# [Exp_99] 잔고 상한을 env 로 뺀다 — 기본값은 종전과 동일(100ms).
#   ★이 상한이 **주입 비율을 잘라먹는다**는 것이 Exp_99 의 발견이다.
#   feeder 가 틱마다 예산×비율을 넣는데(A 210ms, B 90ms), 상한이 100ms 면
#   A 는 210→100 으로 클램프되고 B 는 90 그대로다 → 실효 주입비 100:90 = 1.11:1
#   (목표 2.33 이 아니다). 예산을 4배로 올리면 A 840→100, B 360→100 으로
#   **둘 다** 클램프되어 비율 정보가 완전히 소멸한다(실측 1.00/0.98/1.00).
#   요청 1건의 실행시간이 상한보다 작을 때만 비율이 성립했다(mt=8, 82ms → 2.29).
CREDIT_CAP_US = float(os.environ.get("GATE_CREDIT_CAP_US", "100000"))   # 잔고 상한

# [Exp_124] 되갚음(구 동작) 대조 스위치. 1 이면 Exp_123 까지의 회계를 그대로 쓴다.
#   ★새 상수가 아니라 **대조 스위치**다 — 수정 전후를 같은 하네스로 재려면 필요하다.
LEGACY_REPAY = os.environ.get("GATE_LEGACY_REPAY", "0") == "1"


class Tenant:
    __slots__ = ("name", "queue", "armed", "credit_us", "granted_us",
                 "charged_us", "charged_extra_us", "done_n", "done_extra_n",
                 "unlimited", "last_run_t", "scheduling_weight_us",
                 "virtual_service", "inflight", "last_dispatch")

    def __init__(self, name):
        self.name = name
        self.queue = deque()      # 대기 요청 (req 객체 — dict)
        self.armed = False        # time_mode 1
        self.unlimited = True     # time_credit -1 상태 (기본: 게이트 없음)
        self.credit_us = 0.0
        self.granted_us = 0.0     # 누적 주입 예산 (deficit 정규화 분모)
        # [Exp_124] 계약 회계와 편승 회계를 분리한다.
        #   charged_us       = **계약분**. 크레딧으로 실행된 것. 몫 이행 판정의 분자다
        #   charged_extra_us = **편승분**. work-conserving 폴백으로 실행된 것.
        #     아무도 안 쓰던 시간을 쓴 것이므로 계약 이행 판정에 넣지 않는다.
        #     ★회계에서 빼는 것과 안 보이게 하는 것은 다르다 — stats() 로 그대로 노출한다
        self.charged_us = 0.0
        self.charged_extra_us = 0.0
        self.done_n = 0
        self.done_extra_n = 0
        # [Exp_124] 동률 깨기용. 계약비가 같을 때 **최근에 덜 돌린 쪽**을 먼저 준다.
        #   ★이것이 없으면 min() 이 항상 먼저 등록된 테넌트를 골라 조용히 편향된다
        #     (실측: 0.5:0.5 에서 지분 0.637). 0.7/0.3 에서는 계약비가 정확히 같아지는
        #     일이 드물어 드러나지 않았다 — 몫이 같을 때만 나타나는 편향이었다.
        self.last_run_t = 0.0
        # Relative nominal grants set scheduling weights independently of the
        # capped credit stock and accepted lifetime grant accounting.
        self.scheduling_weight_us = 1.0
        self.virtual_service = 0.0
        self.inflight = 0
        self.last_dispatch = 0


class GateCore:
    """단일 PE 의 요청 스케줄러. run_fn(req)->None 은 호출 시간 회계를
    바깥에서 하지 않는다 — GateCore.step() 이 실측·차감한다."""

    def __init__(self, run_fn, clock=time.monotonic, work_conserving=True):
        self._run = run_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._tenants = {}
        self._service_frontier = 0.0
        self._dispatch_sequence = 0
        self._weights = {}
        self._weight_total = 1.0
        # [Exp_85] work_conserving: 크레딧 소진해도 일 있으면 후순위로 서비스(idle 안 함).
        #   False = 기존 strict(non-work-conserving, 크레딧 소진 시 유휴 — 회귀/대조용).
        self.work_conserving = work_conserving

    # ---- 테넌트 관리 ----
    def register(self, name):
        with self._lock:
            if name not in self._tenants:
                self._tenants[name] = Tenant(name)
                self._tenants[name].scheduling_weight_us = self._weights.get(name, 1.0)
                self._tenants[name].virtual_service = self._service_frontier
            return self._tenants[name]

    def unregister(self, name):
        with self._lock:
            t = self._tenants.pop(name, None)
        return [] if t is None else list(t.queue)   # 미처리 요청 반환(호출자가 정리)

    def tenants(self):
        with self._lock:
            return list(self._tenants)

    def configure_weights(self, weights):
        """Atomically declare target weights, independently of credit refills.

        Without a declared policy, legacy accepted-deficit selection is retained.
        Whole-policy updates prevent mixed feeder generations from creating
        unbounded scheduling debt during a common budget rescale.
        """
        try:
            policy = {name: float(value) for name, value in weights.items()}
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("weights must map tenant names to positive finite values") from exc
        total = sum(policy.values())
        if (not policy or not math.isfinite(total) or
                any(not isinstance(name, str) or not name or
                    not math.isfinite(value) or value <= 0
                    for name, value in policy.items())):
            raise ValueError("weights must map tenant names to positive finite values")
        with self._lock:
            self._weights = policy
            self._weight_total = total
            for name, tenant in self._tenants.items():
                tenant.scheduling_weight_us = policy.get(name, 1.0)

    # ---- 제어 명령 (libbless 계열) ----
    def cmd(self, name, cmd, arg=None):
        """time_mode/time_credit/time_add 처리. 반환: 응답 문자열 or None."""
        with self._lock:
            t = self._tenants.get(name)
            if t is None:
                return None
            if cmd == "time_mode":
                t.armed = (int(arg) == 1)
                if t.armed:
                    t.unlimited = False
                return None
            if cmd == "time_credit":
                v = int(arg)
                if v < 0:                    # -1 = unlimited (게이트 해제)
                    t.unlimited = True
                    t.credit_us = 0.0
                else:
                    t.unlimited = False
                    t.credit_us = float(min(v, CREDIT_CAP_US))
                return None
            if cmd == "time_add":
                v = float(arg)
                if v > 0 and not self._weights:
                    t.scheduling_weight_us = v
                # [Exp_124 1-B 분모] **쓰지 못한 몫은 준 것이 아니다.**
                #   잔고는 상한(CREDIT_CAP_US)이 있는데 분모만 무한히 쌓이면,
                #   쉬는 테넌트의 charged/granted 가 0 으로 내려가 복귀 시 독식한다
                #   (Exp_123 4-B: 편승 직후 상대가 0.07/s 로 굶었다).
                #   상한에 걸려 버려진 주입은 분모에 넣지 않는다. 새 상수 없음 —
                #   기존 상한을 재사용한다.
                before = t.credit_us
                t.credit_us = min(t.credit_us + v, CREDIT_CAP_US)
                if LEGACY_REPAY:
                    t.granted_us += v          # 대조용 구 동작
                else:
                    t.granted_us += (t.credit_us - before)
                return None
            if cmd == "time_stats":
                # libbless 형식 유지 (feeder read_time_stats 정규식 호환)
                return (f"[npu-proxy] mode={1 if t.armed else 0} "
                        f"time_credit={int(t.credit_us)} "
                        f"total={int(t.charged_us)} kernels={t.done_n}")
        return None

    # ---- 제출 ----
    def submit(self, name, req):
        with self._lock:
            t = self._tenants[name]
            if not t.queue and not t.inflight:
                self._advance_frontier()
                # Idle time does not earn priority. Keep any existing service
                # lead rather than moving a returning tenant backwards.
                t.virtual_service = max(t.virtual_service, self._service_frontier)
            t.queue.append(req)

    def _advance_frontier(self):
        """Called under the lock; executing requests still count as active."""
        active = [t.virtual_service for t in self._tenants.values()
                  if t.queue or t.inflight]
        if active:
            self._service_frontier = max(self._service_frontier, min(active))

    def _key(self, t):
        """Least normalized service first, with dispatch-order tie breaking."""
        if LEGACY_REPAY or not self._weights:
            return (t.charged_us / max(t.granted_us, 1.0), t.last_run_t)
        return (t.virtual_service, t.last_dispatch)

    # ---- 선택 + 실행 (스케줄러 루프가 반복 호출) ----
    def _eligible(self):
        self._advance_frontier()
        ready = [t for t in self._tenants.values() if t.queue]
        if not ready:
            return None, False
        cand = [t for t in ready
                if t.unlimited or (not t.armed) or t.credit_us > 0]
        if cand:
            # Capped stock controls eligibility, never the scheduling weight.
            return min(cand, key=self._key), False
        # [Exp_85] work-conserving: 전원 크레딧 소진이어도 일이 있으면 유휴 대신
        #   서비스한다. 크레딧은 "누가 먼저"만 정하고 "멈출지"는 정하지 않는다 —
        #   Exp_84/85 지연 악화(non-work-conserving idle)의 처방.
        if not self.work_conserving:
            return None, False                # 기존 strict: 전원 credit 소진 → 유휴
        # Idle-capacity borrowing does not enter contractual service or debt.
        return min(ready, key=self._key), True

    def step(self):
        """Execute one request and account its real elapsed generation time."""
        with self._lock:
            t, extra = self._eligible()
            if t is None:
                return None
            req = t.queue.popleft()
            t.inflight += 1
            self._dispatch_sequence += 1
            t.last_dispatch = self._dispatch_sequence
            use_weighted_service = bool(self._weights) and not LEGACY_REPAY
            dispatch_weight = t.scheduling_weight_us / self._weight_total
        s = self._clock()
        try:
            self._run(req)
            dt_us = (self._clock() - s) * 1e6
            with self._lock:
                if extra and not LEGACY_REPAY:
                    # Borrowing idle capacity incurs neither credit debt nor
                    # contractual scheduling service to repay on peer return.
                    t.charged_extra_us += dt_us
                    t.done_extra_n += 1
                else:
                    t.charged_us += dt_us
                    if use_weighted_service:
                        t.virtual_service += dt_us / dispatch_weight
                    if t.armed and not t.unlimited:
                        t.credit_us -= dt_us
                t.done_n += 1
                t.last_run_t = self._clock()
        finally:
            with self._lock:
                t.inflight -= 1
                self._advance_frontier()
        return (t.name, req, dt_us)

    # ---- 상태 ----
    def stats(self):
        with self._lock:
            return {n: {"armed": t.armed, "unlimited": t.unlimited,
                        "credit_us": round(t.credit_us),
                        "granted_us": round(t.granted_us),
                        # 계약분 / 편승분을 나눠 노출한다 (Exp_124 1-D:
                        # 회계에서 빼는 것과 안 보이게 하는 것은 다르다)
                        "charged_us": round(t.charged_us),
                        "charged_extra_us": round(t.charged_extra_us),
                        "done": t.done_n, "done_extra": t.done_extra_n,
                        "scheduling_weight_us": t.scheduling_weight_us,
                        "virtual_service": t.virtual_service,
                        "inflight": t.inflight,
                        "queue": len(t.queue)}
                    for n, t in self._tenants.items()}
