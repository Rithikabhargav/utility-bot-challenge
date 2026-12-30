"""Workers: claim a job from the table, run it, repeat.

Two kinds of job exist. 'browser' jobs sign in to a utility portal (slow, one isolated session each).
'general' jobs are light work such as checking an uploaded file. A deployment runs each kind in its own
pool by passing a different `kinds` value; the code is the same.

In this demo the workers run inside the app process, because the mock portal and its simulated clock
live there. Nothing in the logic depends on that.
"""
import time

from . import jobs, orchestrator as orc


def run_next(worker="worker-1", kinds=("browser", "general"), emit=None):
    orc.expire_holds()
    job = jobs.claim(worker, kinds)
    return orc.run_job(job, emit) if job else None


def drain(emit=None, kinds=("browser", "general"), worker="worker-1", max_wait=3.0):
    """Runs jobs until none can be claimed. Waits briefly for retries that are about to come due."""
    out = []
    while True:
        r = run_next(worker, kinds, emit)
        if r is not None:
            out.append(r)
            continue
        due = jobs.next_due(kinds)
        if due is None or due > max_wait:
            return out
        time.sleep(due + 0.02)
