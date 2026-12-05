"""Wait for real M43 worker publication through the native foreground pump."""
import time


def drain_reads(monitor, timeout=5):
    deadline=time.monotonic()+timeout
    while True:
        monitor._poll_detail_reads()
        if (monitor._read_flight is None and monitor._drill_request is None
                and monitor._pending_log_fetch is None):
            return
        assert time.monotonic()<deadline, 'native detail read did not complete'
        time.sleep(.005)
