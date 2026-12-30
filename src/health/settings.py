"""Health-watch thresholds and cadence, from ``config/health_watch.json``.

Re-read on every sample, so retuning a threshold needs no hub restart. The
file, then its optional git-ignored ``health_watch.local.json`` sibling, is
merged over :data:`DEFAULTS` one section deep, so a partial file only
overrides what it names.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, Optional

from ..atomic_write import read_json

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PATH = PROJECT_ROOT / "config" / "health_watch.json"

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "interval_s": 600,
    "boot_delay_s": 15,
    "history_hours": 24,
    "stale_after_intervals": 3,
    "top_n": 15,
    "ignore_processes": ["System Idle Process"],
    "reboot_only_processes": [
        "System", "Registry", "Memory Compression", "smss.exe", "csrss.exe",
        "wininit.exe", "services.exe", "lsass.exe",
    ],
    "attribution_share": 0.5,
    "leak": {
        "window_hours": 6,
        "min_samples": 4,
        "min_span_hours": 0.5,
        "min_rising_fraction": 0.6,
    },
    "process": {
        "handles": {"watch_value": 300000, "act_value": 1000000,
                    "watch_rate_per_hour": 5000, "act_rate_per_hour": 30000, "rate_min_value": 20000},
        "memory_mb": {"watch_value": None, "act_value": None,
                      "watch_rate_per_hour": 300, "act_rate_per_hour": 2000, "rate_min_value": 1000},
        "gdi": {"watch_value": 5000, "act_value": 9000,
                "watch_rate_per_hour": 200, "act_rate_per_hour": 1000, "rate_min_value": 1000},
        "user": {"watch_value": 5000, "act_value": 9000,
                 "watch_rate_per_hour": 200, "act_rate_per_hour": 1000, "rate_min_value": 1000},
        "threads": {"watch_value": 2000, "act_value": 5000,
                    "watch_rate_per_hour": 100, "act_rate_per_hour": 500, "rate_min_value": 300},
    },
    "flags": {
        # Windows calls a window hung after 5 s, which any busy app reaches; only one that is still hung a
        # reading later counts. The memory floor keeps small idle helpers, which wait for work all day, out.
        "stuck": {"not_responding_minutes": 10, "flat_minutes": 60, "flat_cpu_s": 0.1,
                  "holding_memory_mb": 500, "holding_handles": 5000},
        # Percent of one core. Memory growth uses process.memory_mb's own watch limits.
        "runaway": {"cpu_core_percent": 90, "cpu_minutes": 60},
        "orphaned": {"min_age_minutes": 30},
    },
    "resource": {
        "enabled": True,
        "interval_s": 60,
        "boot_delay_s": 20,
        "stale_after_intervals": 3,
        "history_days": 14,
        "summary_days": 7,
        "min_coverage_percent": 50,
        "ram_free_percent": {"alert_below": 10, "sustain_samples": 3},
        "disk_free_gb": {"alert_below": 10, "sustain_samples": 3},
        "disk_latency": {"alert_above_ms": 500, "sustain_samples": 2, "min_ios": 5},
        # Busy, queued and slow together; the measured starvation read 100 % busy, queue 14-34, 240 ms.
        "disk_load": {"busy_watch_percent": 90, "queue_watch": 4, "latency_watch_ms": 30, "watch_sustain_samples": 3,
                      "busy_alert_percent": 95, "queue_alert": 8, "latency_alert_ms": 100, "alert_sustain_samples": 5},
        # Whole-machine CPU, in one-minute samples (at most 60 are kept). A test run pins every core for
        # minutes, so only a load that outlasts one counts.
        "cpu_load": {"watch_percent": 90, "watch_sustain_samples": 15,
                     "act_percent": 95, "act_sustain_samples": 30},
        "alert": {"enabled": True, "cooldown_hours": 6, "retry_after_s": 600, "category": "attention",
                  "script": None, "timeout_s": 30},
    },
    "ports": {
        "enabled": True,
        "interval_s": 30,
        "boot_delay_s": 10,
        "history_hours": 24,
        "stale_after_intervals": 4,
        "hold_minutes": 15,
        "top_n": 10,
        "events_interval_s": 60,
        "events_lookback_hours": 24,
        "event_hold_hours": 1,
        "event_keep_days": 30,
        "window_s": 60,
        "window_interval_s": 1,
        # Below this share of either range the tally runs at the idle interval; the act line is 80.
        "window_arm_percent": 25,
        "window_idle_interval_s": 10,
        "window_confirm_percent": 25,
        # A sample at or above this TIME_WAIT keeps its sockets grouped by port: the rest level is about 400.
        "wave_time_wait": 1500,
        # The owner-armed socket trace (port_trace): seconds read before an event and after it (a
        # refused port reservation lands up to about 2.5 s after the event's stamp), how long the
        # save task may take before "not saved", a cap on the events one read counts, and the port
        # allocations in the window that make a burst: a quarter of a 16,384-port range, the same
        # share the 1 s window needs to confirm a holder.
        "trace_window_s": 5,
        "trace_after_s": 5,
        "trace_wait_s": 600,
        # How long a 4231/4266 with low port readings stays watch while its trace is pending: two event
        # reads plus a scan of up to 180 s for a 512 MB save, with a minute to spare.
        "trace_hold_s": 420,
        "trace_max_events": 200000,
        "trace_burst_ports": 4096,
        "tcp_percent": {"watch": 50, "act": 80},
        "udp_percent": {"watch": 50, "act": 80},
        "tcp_time_wait": {"watch": 4000, "act": 10000},
        # A 4231/4266 with no allocation burst and fewer ports than this in use (percent of the range
        # less its excluded ports) is one refused call, so it is watch.
        "event_quiet_percent": 10,
    },
    "docker_disk": {
        "enabled": True,
        # The disk grows over weeks, so one cheap read a day is plenty; each read is one
        # file stat plus two short wsl.exe calls.
        "interval_s": 86400,
        "boot_delay_s": 120,
        "stale_after_intervals": 2,
        # The file's size is judged against this, so 70 % (140 GB) is watch and 90 % (180 GB) is act: an
        # early warning, well under the virtual disk's own ceiling. null judges against that ceiling instead.
        "cap_gb": 200,
        # null: the file under %LOCALAPPDATA% where Docker Desktop keeps it (docker_disk.default_vhdx_path).
        # Docker's settings file does not record a moved disk image location, so a machine
        # whose disk lives elsewhere sets this in config/health_watch.local.json.
        "vhdx_path": None,
        "watch_percent": 70,
        "act_percent": 90,
    },
    "tailscale_keys": {
        "enabled": True,
        "interval_s": 900,
        "boot_delay_s": 30,
        "stale_after_intervals": 3,
        "warn_days": 14,
        # Telegram delivery; off, an alert is still raised in the hub log and the payload. The
        # transport's other keys (category, script, timeout_s) come from resource.alert.
        "alert": {"enabled": True},
    },
    "system": {
        "commit_percent": {"watch": 85, "act": 95},
        "ram_available_percent": {"watch": 10, "act": 5, "below": True},
        "nonpaged_pool_percent": {"watch": 6, "act": 10},
        "paged_pool_percent": {"watch": 15, "act": 25},
        "total_handles": {"watch": 2000000, "act": 4000000},
        "tcp_time_wait": {"watch": 4000, "act": 10000},
        "ephemeral_ports_percent": {"watch": 50, "act": 80},
        "disk_free_percent": {"watch": 15, "act": 5, "below": True},
    },
}


def _merge(merged: Dict[str, Any], data: Any) -> None:
    """Fold one parsed config file into ``merged`` (a non-dict file adds nothing)."""
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            for sub, sub_value in value.items():
                if sub.startswith("_"):
                    continue
                if isinstance(sub_value, dict) and isinstance(merged[key].get(sub), dict):
                    merged[key][sub].update(sub_value)
                else:
                    merged[key][sub] = sub_value
        else:
            merged[key] = value


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    """The effective config: the file, then its git-ignored ``.local.json`` sibling, over the defaults.

    The sibling holds what differs per machine (a Docker disk on another drive),
    so that stays out of the shared file."""
    merged = copy.deepcopy(DEFAULTS)
    base = path or DEFAULT_PATH
    _merge(merged, read_json(base, "health watch config"))
    _merge(merged, read_json(base.with_suffix(".local.json"), "health watch local config"))
    return merged
