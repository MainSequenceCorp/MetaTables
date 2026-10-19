"""Start the daily security check Job on demand, for the Admin (ADR 0023).

The Job is the `check-security` resource of this branch's API workflow; the
API's workload may run it (`policy: editor`). One run at a time.
"""

from datetime import UTC, datetime

SECURITY_CHECK_JOB = "MetaTables security check"
ACTIVE_RUN_STATUSES = frozenset({"PENDING", "QUEUED", "RUNNING"})


class SecurityCheckUnavailable(RuntimeError):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def start_security_check_job():
    """Start one admin-triggered run, unless one is already pending or running."""
    from mainsequence.client.models_helpers import Job, JobRun

    try:
        jobs = list(Job.filter(name=SECURITY_CHECK_JOB, timeout=60))
        if len(jobs) != 1:
            raise SecurityCheckUnavailable(503, "This branch has no security check Job. Deploy the API workflow.")
        job = jobs[0]
        if str(job.image_status or "").lower() != "ready":
            raise SecurityCheckUnavailable(409, "The security check Job's image is not ready yet.")
        if any(str(run.status or "").upper() in ACTIVE_RUN_STATUSES
               for run in JobRun.filter(job__uid=str(job.uid), timeout=60)):
            raise SecurityCheckUnavailable(409, "A security check is already running.")
        requested_at = datetime.now(UTC).isoformat()
        job.run_job(timeout=60, command_args=["--trigger", "admin"])
    except SecurityCheckUnavailable:
        raise
    except Exception as exc:
        raise SecurityCheckUnavailable(503, "The platform could not start the security check Job.") from exc
    return dict(job_uid=str(job.uid), requested_at=requested_at)
