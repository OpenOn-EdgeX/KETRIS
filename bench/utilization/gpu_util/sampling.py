"""Keep the one-second counter clock independent of Kubernetes inspections."""
import time


def sample_window(start_ns,duration_s,collect,emit,stop,clock=time.monotonic_ns,wait=None):
    """Emit real completion timestamps; skip missed slots without catch-up bursts."""
    wait=stop.wait if wait is None else wait
    end_ns=start_ns+round(duration_s*1e9);slot=0;period_ns=1_000_000_000
    while not stop.is_set():
        target=start_ns+slot*period_ns
        if target>=end_ns:return
        delay=(target-clock())/1e9
        if delay>0:wait(delay)
        if stop.is_set() or clock()>=end_ns:return
        row,sample=collect()
        emit(row,sample)
        # The source response supplies the timestamp. Never synthesize/relabel one.
        completed=max(clock(),sample['monotonic_ns'])
        slot=max(slot+1,(completed-start_ns)//period_ns+1)
