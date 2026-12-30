"""The native service and window reads, against this machine."""

from __future__ import annotations

import os

import psutil
import pytest

from src.health.probes import win_context

pytestmark = pytest.mark.skipif(not win_context.available(), reason="native Windows reads")


def test_the_service_list_holds_the_services_and_not_this_process():
    pids = win_context.service_pids()
    known = psutil.win_service_get("EventLog").pid()
    assert known in pids and os.getpid() not in pids


def test_the_window_read_answers_or_says_it_cannot_see_the_desktop():
    try:
        windows = win_context.windows_responding()
    except OSError as exc:
        assert "no window" in str(exc)
    else:
        assert windows and all(isinstance(answers, bool) for answers in windows.values())
