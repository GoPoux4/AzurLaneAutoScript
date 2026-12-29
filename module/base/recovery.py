import threading
import time


RECOVERY_ATTEMPTS = 3
RECOVERY_INTERVAL = 60


def wait_for_recovery(*events):
    """Wait between recovery attempts, allowing stop/update requests to cancel."""
    sleeper = threading.Event()
    deadline = time.monotonic() + RECOVERY_INTERVAL
    while True:
        if any(event is not None and event.is_set() for event in events):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        sleeper.wait(min(1, remaining))
