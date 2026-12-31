"""Which processes are the roots of the launcher's running Jobs.

app-launcher owns the Jobs and lists each running one's root process in
``GET /api/jobs/running``; every process under a root is that Job's. A Job is
started by the launcher's ``run-job`` executor, so a process under one that the
list does not name may still be a Job's: :func:`is_executor` tells it apart
while the list is not complete.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

BASE_URL_ENV = "APP_LAUNCHER_BASE_URL"  # empty: this machine has no launcher
_DEFAULT_BASE_URL = "https://127.0.0.1:8445"  # port-host-exempt: the default behind APP_LAUNCHER_BASE_URL
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
# Loopback answers in milliseconds, and a sample waits for it.
_TIMEOUT_S = 1.0
# A launcher that is down is not asked at every sample: a refused connection takes the whole timeout on Windows.
_RETRY_S = 15.0

OK, PARTIAL, UNKNOWN, OFF = "ok", "partial", "unknown", "off"
_EXECUTOR = re.compile(r"launcher\.py run-job(?:\s|$)")


@dataclass(frozen=True)
class RunningJobs:
    """``roots`` is ``{pid: (start time, job id)}``. While ``state`` is ``unknown`` they are the last ones listed."""

    state: str = UNKNOWN
    reason: Optional[str] = "the launcher's running Jobs were not read yet"
    roots: Dict[int, Tuple[float, str]] = field(default_factory=dict)
    unconfirmed: int = 0

    @property
    def complete(self) -> bool:
        return self.state in (OK, OFF)

    def view(self) -> Dict[str, Any]:
        return {"state": self.state, "reason": self.reason, "unconfirmed": self.unconfirmed}


def is_executor(row: Dict[str, Any]) -> bool:
    """Whether ``row`` is the launcher's process that runs one Job."""
    return str(row["name"]).lower().startswith("python") and bool(_EXECUTOR.search(row["cmdline"] or ""))


def _parse(body: Any) -> RunningJobs:
    roots = {int(job["pid"]): (float(job["pid_create_time"]), str(job["job_id"])) for job in body["jobs"]}
    unconfirmed = int(body["unconfirmed"])
    if unconfirmed:
        return RunningJobs(PARTIAL, f"the launcher could not confirm {unconfirmed} running Jobs", roots, unconfirmed)
    return RunningJobs(OK, None, roots)


class JobsReader:
    """Not thread-safe: one sampler thread owns it, and its one kept-open connection."""

    def __init__(self, base_url: Optional[str] = None, *, transport: Optional[httpx.BaseTransport] = None,
                 steady: Callable[[], float] = time.monotonic) -> None:
        raw = base_url if base_url is not None else os.environ.get(BASE_URL_ENV, _DEFAULT_BASE_URL)
        self._base = raw.strip().rstrip("/")
        self._transport, self._steady = transport, steady
        self._client: Optional[httpx.Client] = None
        self._retry_at = float("-inf")
        self._last = RunningJobs()

    def read(self) -> RunningJobs:
        if not self._base:
            return RunningJobs(OFF, f"{BASE_URL_ENV} is empty")
        if self._steady() < self._retry_at:
            return self._last
        try:
            now = _parse(self._get())
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            now = self._failed(f"the launcher's running Jobs could not be read ({type(exc).__name__})")
        except (KeyError, TypeError, ValueError):
            now = self._failed("the launcher's running Jobs came back in a form this hub does not know")
        if now.state != self._last.state:
            logger.info("ℹ️ lane sampler: running Jobs are %s%s", now.state, f": {now.reason}" if now.reason else "")
        self._last = now
        return now

    def _get(self) -> Any:
        if self._client is None:
            # The launcher's certificate names its tailnet host, or is self-signed; only loopback goes unverified.
            verify = httpx.URL(self._base).host not in _LOOPBACK
            self._client = httpx.Client(verify=verify, timeout=_TIMEOUT_S, trust_env=False, transport=self._transport)
        # security-exempt: the base URL is the owner's own setting or the loopback default; no request reaches it
        answer = self._client.get(f"{self._base}/api/jobs/running")
        answer.raise_for_status()
        return answer.json()

    def _failed(self, reason: str) -> RunningJobs:
        self._retry_at = self._steady() + _RETRY_S
        return replace(self._last, state=UNKNOWN, reason=reason, unconfirmed=0)
