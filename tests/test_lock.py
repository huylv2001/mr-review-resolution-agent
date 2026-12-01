import multiprocessing
import time

import pytest

from mr_agent.lock import LockTimeout, run_lock


def _hold(home, started, release):
    with run_lock(home):
        started.set()
        release.wait(10)


def test_lock_is_exclusive_across_processes_and_times_out(tmp_path):
    started, release = multiprocessing.Event(), multiprocessing.Event()
    p = multiprocessing.Process(target=_hold, args=(tmp_path, started, release))
    p.start()
    try:
        assert started.wait(10)
        t = time.time()
        with pytest.raises(LockTimeout):
            with run_lock(tmp_path, timeout_s=0.3):
                pass
        assert time.time() - t >= 0.3
    finally:
        release.set()
        p.join()
    with run_lock(tmp_path, timeout_s=1):  # free again once the holder exits
        pass
