"""core.watch — the proactive tier: what the assistant NOTICED, never what it did.

    caelestia-assist watch                 # one calm read-only pass
    caelestia-assist watch --json          # the same, machine-readable
    caelestia-assist watch --record        # also append one battery/thermal sample

Everything the assistant already computes is only useful if somebody asks.
``watch`` asks for you: it runs the existing read-only engines over the live
machine and reports only what deserves attention, ranked, with the evidence
and an inert suggestion.

  battery     power_advisor.advise_battery over the recorded drain history
  thermal     power_advisor.advise_thermal over the recorded temperatures
  config      settings.envaudit.audit over shell.json (WARN / CRITICAL only)
  decisions   the unified inbox (proposals waiting on you)

This module owns NO algorithm of its own beyond the thresholds that turn an
engine's output into "worth interrupting for" — the forecasting, changepoint
and audit logic is the other modules', reused verbatim.

HONESTY
- Thin history ABSTAINS with the reason (listed under ``skipped``); it is never
  turned into a guess. Irregularly spaced samples are refused too, because the
  Holt recursion assumes uniform spacing.
- A quiet machine says so: "nothing needs your attention" is a result.
- Suggestions are inert ``SUGGESTED_NOT_EXECUTED`` strings; nothing here
  applies, executes, or touches the network.

WRITES: none by default. ``--record`` appends one sample to the assistant's own
bounded history file (``$XDG_STATE_HOME/caelestia-assistant/watch-history.json``)
— never to shell.json, never anywhere else. Run it from a timer to give the
forecasts something to work with.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from assistant.capabilities.diagnostics import telemetry
from . import power_advisor

__all__ = ["observe", "read_battery", "read_thermal", "History",
           "regular_series", "render", "main"]

CRITICAL, WARN, INFO = "CRITICAL", "WARN", "INFO"
_ORDER = {CRITICAL: 0, WARN: 1, INFO: 2}

# Thresholds that turn an engine's forecast into "worth interrupting for".
BATTERY_WARN_MIN = 120.0       # projected to hit the low threshold within 2 h
BATTERY_CRIT_MIN = 45.0
THERMAL_WARN_MIN = 30.0        # projected to cross the high threshold in 30 min
MAX_SAMPLES = 96               # bounded history
MAX_IRREGULARITY = 2.5         # longest gap / shortest gap tolerated


# ---------------------------------------------------------------------------
# Live probes. Probe implementations live in diagnostics.telemetry; these
# adapters preserve watch's historical return shapes for callers.
# ---------------------------------------------------------------------------

def _sysfs_probe_pattern(root_or_pattern: str, filename: str) -> str:
    """Accept both the historical sysfs directory and an injected file glob."""
    path = str(root_or_pattern)
    if path.endswith("/" + filename):
        return path
    return str(Path(path) / "*" / filename)


def read_battery(root_or_pattern: str = "/sys/class/power_supply") -> Optional[Dict[str, Any]]:
    """First battery's percentage and charging state, or None if unavailable.

    For compatibility, callers may pass either the old power-supply directory
    or a capacity-file glob (the latter is what fixtures.telemetry_tree exposes).
    """
    result = telemetry.read_battery(_sysfs_probe_pattern(root_or_pattern, "capacity"))
    batteries = result.get("batteries", [])
    if not batteries:
        return None
    first = batteries[0]
    return {"pct": float(first["capacity_pct"]),
            "charging": bool(first["charging"])}


def read_thermal(root_or_pattern: str = "/sys/class/thermal") -> Optional[float]:
    """Hottest thermal-zone reading in millidegrees C, or None if unavailable."""
    result = telemetry.read_thermal(_sysfs_probe_pattern(root_or_pattern, "temp"))
    temps = [float(row["temp_mc"]) for row in result.get("zones", [])]
    return max(temps) if temps else None


# ---------------------------------------------------------------------------
# History: the assistant's own bounded sample file.
# ---------------------------------------------------------------------------

def default_history_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "caelestia-assistant" / "watch-history.json"


def _finite_number(value: Any) -> Optional[float]:
    """Convert JSON numeric values, rejecting booleans, NaN and infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class History:
    """Bounded, validated samples: epoch seconds, battery %, charging, millidegrees C."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else default_history_path()
        self.invalid_reasons: List[Dict[str, str]] = []

    def load(self) -> List[Dict[str, Any]]:
        self.invalid_reasons = []
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            self.invalid_reasons.append({
                "source": "history",
                "reason": f"history could not be read: {exc}",
            })
            return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            self.invalid_reasons.append({
                "source": "history",
                "reason": f"history JSON is invalid: {exc}",
            })
            return []

        if not isinstance(data, dict) or not isinstance(data.get("samples"), list):
            self.invalid_reasons.append({
                "source": "history",
                "reason": "history must contain a samples list; no samples were used",
            })
            return []

        valid: List[Dict[str, Any]] = []
        for index, row in enumerate(data["samples"]):
            number = index + 1
            if not isinstance(row, dict):
                self.invalid_reasons.append({
                    "source": "history",
                    "reason": f"sample {number} is not an object and was ignored",
                })
                continue
            timestamp = _finite_number(row.get("t"))
            if timestamp is None or timestamp <= 0:
                self.invalid_reasons.append({
                    "source": "history",
                    "reason": f"sample {number} has an invalid timestamp and was ignored",
                })
                continue

            battery = row.get("bat")
            if battery is not None:
                battery = _finite_number(battery)
                if battery is None or not 0 <= battery <= 100:
                    self.invalid_reasons.append({
                        "source": "battery",
                        "reason": f"sample {number} has an invalid battery percentage and was ignored",
                    })
                    battery = None

            charging = row.get("chg", False)
            if not isinstance(charging, bool):
                if isinstance(charging, int) and charging in (0, 1):
                    charging = bool(charging)
                else:
                    if row.get("bat") is not None:
                        self.invalid_reasons.append({
                            "source": "battery",
                            "reason": f"sample {number} has an invalid charging flag and was ignored",
                        })
                        battery = None
                    charging = False

            temperature = row.get("temp")
            if temperature is not None:
                temperature = _finite_number(temperature)
                if temperature is None:
                    self.invalid_reasons.append({
                        "source": "thermal",
                        "reason": f"sample {number} has an invalid temperature and was ignored",
                    })
                    temperature = None

            valid.append({
                "t": timestamp,
                "bat": battery,
                "chg": charging,
                "temp": temperature,
            })
        return valid

    def append(self, sample: Dict[str, Any]) -> Optional[str]:
        """Atomically append one sample.

        Returns None on a clean save, otherwise a message for the report
        (a timer must not crash). A file that did not load cleanly is kept
        under a new name first, so rewriting never destroys what was in it.
        """
        tmp = self.path.with_name(self.path.name + ".tmp")
        notice: Optional[str] = None
        try:
            rows = (self.load() + [sample])[-MAX_SAMPLES:]
            if self.invalid_reasons and self.path.is_file():
                backup = self.path.with_name(
                    f"{self.path.name}.corrupt-{time.time_ns()}")
                os.replace(self.path, backup)
                notice = ("the previous history had unreadable entries; "
                          f"it was kept as {backup}")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"samples": rows}, allow_nan=False)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        except (OSError, TypeError, ValueError) as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return f"history sample was not saved: {exc}" + (
                f" ({notice})" if notice else "")
        return notice




def _validate_battery_sample(row: Dict[str, Any], value: float) -> Optional[str]:
    if not 0 <= value <= 100:
        return "battery percentage is outside [0, 100]"
    if not isinstance(row.get("chg", False), bool):
        return "battery charging state is not boolean"
    return None


def _validate_thermal_sample(_row: Dict[str, Any], value: float) -> Optional[str]:
    # Values are millidegrees C; negative readings above absolute zero are valid.
    if value < -273150:
        return "temperature is below absolute zero"
    return None


def _keep_all_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return rows


def _trailing_charging_run(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not rows:
        return []
    state = rows[-1].get("chg", False)
    run: List[Dict[str, Any]] = []
    for row in reversed(rows):
        if row.get("chg", False) != state:
            break
        run.append(row)
    return list(reversed(run))


@dataclass(frozen=True)
class WatchChannel:
    field: str
    label: str
    advisor: Callable[..., Dict[str, Any]]
    observation: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]
    validate_sample: Callable[[Dict[str, Any], float], Optional[str]]
    prepare: Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]



def regular_series(samples: Sequence[Dict[str, Any]], field: str,
                   min_points: int = power_advisor.MIN_POINTS,
                   label: Optional[str] = None
                   ) -> Tuple[Optional[List[float]], float, str]:
    """Return a uniform numeric series or a reason for abstaining.

    Numeric strings are accepted for older hand-written history files;
    malformed, non-finite readings and timestamps are refused, never guessed.
    """
    channel = next((item for item in CHANNELS if item.field == field), None)
    display = label or (channel.label if channel else field)
    rows: List[Dict[str, Any]] = []
    for index, row in enumerate(samples):
        if not isinstance(row, dict):
            return None, 0.0, f"sample {index + 1} is not an object"
        raw_value = row.get(field)
        if raw_value is None:
            continue
        value = _finite_number(raw_value)
        if value is None:
            return None, 0.0, f"sample {index + 1} has a non-numeric {display} reading"
        if channel is not None:
            problem = channel.validate_sample(row, value)
            if problem:
                return None, 0.0, f"sample {index + 1}: {problem}"
        timestamp = _finite_number(row.get("t"))
        if timestamp is None or timestamp <= 0:
            return None, 0.0, f"sample {index + 1} has an invalid timestamp"
        normalized = dict(row)
        normalized["t"] = timestamp
        normalized[field] = value
        rows.append(normalized)

    if channel is not None:
        rows = channel.prepare(rows)
    if len(rows) < min_points:
        return None, 0.0, (f"{len(rows)} usable sample(s), need "
                           f">= {min_points} (run watch --record on a timer)")
    gaps = [rows[i + 1]["t"] - rows[i]["t"] for i in range(len(rows) - 1)]
    if min(gaps) <= 0:
        return None, 0.0, "history timestamps are not increasing"
    if max(gaps) / min(gaps) > MAX_IRREGULARITY:
        return None, 0.0, (f"samples are irregularly spaced "
                           f"({min(gaps) / 60:.0f}-{max(gaps) / 60:.0f} min); "
                           "refusing to forecast on non-uniform data")
    minutes = statistics.median(gaps) / 60.0
    return [float(row[field]) for row in rows], minutes, ""




# ---------------------------------------------------------------------------
# Engine output -> observations.
# ---------------------------------------------------------------------------

def _obs(kind: str, severity: str, headline: str, detail: str,
         suggested: Optional[str] = None, source: str = "") -> Dict[str, Any]:
    return {"kind": kind, "severity": severity, "headline": headline,
            "detail": detail, "suggested": suggested, "source": source}


def battery_observation(adv: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not adv.get("available") or adv.get("charging"):
        return None
    mins = adv.get("minutes_to_low")
    if mins is None or mins > BATTERY_WARN_MIN:
        return None
    sev = CRITICAL if mins <= BATTERY_CRIT_MIN else WARN
    low = adv.get("low_threshold_pct", 20)
    cp = (adv.get("changepoint") or {})
    caveat = (" The drain rate changed recently, so this estimate is rougher "
              "than usual." if cp.get("recent") else "")
    return _obs(
        "battery", sev,
        f"battery will reach {low:g}% in about {mins:.0f} min",
        f"now ~{adv.get('level', 0):.0f}%, draining "
        f"{abs(adv.get('trend_pct_per_hour', 0)):.1f}%/h "
        f"(a rough straight-line estimate, not a guarantee).{caveat}",
        adv.get("suggestion"), "power_advisor.advise_battery")


def thermal_observation(adv: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not adv.get("available"):
        return None
    high = adv.get("high_threshold_mc", 85000.0)
    level = adv.get("level_mc", 0.0)
    mins = adv.get("minutes_to_high")
    if level >= high:
        return _obs("thermal", CRITICAL,
                    f"running hot: ~{level / 1000:.0f}\u00b0C",
                    f"at or above the {high / 1000:.0f}\u00b0C threshold now",
                    adv.get("suggestion"), "power_advisor.advise_thermal")
    if adv.get("rising") and mins is not None and mins <= THERMAL_WARN_MIN:
        return _obs("thermal", WARN,
                    f"temperature heading for {high / 1000:.0f}\u00b0C "
                    f"in about {mins:.0f} min",
                    f"now ~{level / 1000:.0f}\u00b0C and rising "
                    "(a rough straight-line estimate, not a guarantee)",
                    adv.get("suggestion"), "power_advisor.advise_thermal")
    return None



# One table owns each channel's field, label, engine, observation, and history rules.
CHANNELS = (
    WatchChannel("bat", "battery", power_advisor.advise_battery,
                 battery_observation, _validate_battery_sample,
                 _trailing_charging_run),
    WatchChannel("temp", "thermal", power_advisor.advise_thermal,
                 thermal_observation, _validate_thermal_sample,
                 _keep_all_rows),
)

def config_observations(audit: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for check in audit.get("checks", []):
        sev = check.get("severity")
        if sev not in (CRITICAL, WARN):
            continue
        out.append(_obs("config", sev,
                        f"config: {check.get('check')}",
                        str(check.get("detail", "")), None,
                        "settings.envaudit.audit"))
    return out


def inbox_observation(items: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not items:
        return None
    n = len(items)
    top = items[0]
    label = top.get("title") or top.get("summary") or top.get("id") or "a proposal"
    noun = "decision" if n == 1 else "decisions"
    return _obs("decisions", INFO,
                f"{n} {noun} waiting on you",
                f"highest ranked: {label}",
                "run `caelestia-assist inbox list` to review; nothing is "
                "decided without you", "inbox.Inbox.items")


def observe(history: Sequence[Dict[str, Any]] = (),
            audit: Optional[Dict[str, Any]] = None,
            inbox_items: Optional[Sequence[Dict[str, Any]]] = None,
            inbox_error: Optional[str] = None,
            history_errors: Sequence[Dict[str, str]] = ()
            ) -> Dict[str, Any]:
    """Pure assembler: engine outputs in, ranked report and abstentions out."""
    observations: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = [dict(item) for item in history_errors]

    for channel in CHANNELS:
        values, minutes, reason = regular_series(
            history, channel.field, label=channel.label)
        if values is None:
            skipped.append({"source": channel.label, "reason": reason})
            continue
        try:
            adv = channel.advisor(values, sample_minutes=minutes)
        except ValueError as exc:
            skipped.append({"source": channel.label, "reason": str(exc)})
            continue
        if not adv.get("available"):
            skipped.append({"source": channel.label, "reason": str(adv.get("reason"))})
            continue
        found = channel.observation(adv)
        if found:
            observations.append(found)

    if audit is not None:
        observations.extend(config_observations(audit))
    if inbox_items is not None:
        found = inbox_observation(inbox_items)
        if found:
            observations.append(found)
    if inbox_error:
        skipped.append({"source": "inbox", "reason": inbox_error})

    observations.sort(key=lambda o: (_ORDER.get(o["severity"], 3), o["kind"]))
    return {"observations": observations, "skipped": skipped,
            "attention": any(o["severity"] in (CRITICAL, WARN) for o in observations)}




# ---------------------------------------------------------------------------
# Rendering + CLI.
# ---------------------------------------------------------------------------

def render(report: Dict[str, Any]) -> List[str]:
    obs = report["observations"]
    if not obs:
        lines = ["nothing needs your attention."]
    else:
        lines = [f"{len(obs)} thing{'s' if len(obs) != 1 else ''} I noticed "
                 "(read-only; nothing was changed):"]
        for o in obs:
            lines.append(f"  [{o['severity']:<8}] {o['headline']}")
            lines.append(f"             {o['detail']}")
            if o.get("suggested"):
                lines.append(f"             {o['suggested']}")
    for s in report.get("skipped", []):
        lines.append(f"  (not checked: {s['source']} \u2014 {s['reason']})")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="caelestia-assist watch",
        description="proactive, read-only pass over battery, temperature, "
                    "config health and pending decisions; reports only what "
                    "deserves attention")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--record", action="store_true",
                    help="append one battery/thermal sample to the assistant's "
                         "own history file (the only write; run from a timer)")
    ap.add_argument("--history", help="history file override")
    ap.add_argument("--file", help="shell.json override for the config audit")
    ap.add_argument("--no-inbox", action="store_true",
                    help="skip the pending-decisions check")
    args = ap.parse_args(argv)

    hist = History(Path(args.history) if args.history else None)
    record_error: Optional[str] = None
    if args.record:
        bat = read_battery()
        temp = read_thermal()
        if bat is None and temp is None:
            print("watch: no battery or thermal sensor found; nothing recorded")
        else:
            record_error = hist.append({
                "t": int(time.time()),
                "bat": bat["pct"] if bat else None,
                "chg": bool(bat and bat["charging"]),
                "temp": temp,
            })

    audit = None
    if args.file:
        target = Path(args.file)
    else:
        from assistant.capabilities.settings.cli import default_target
        target = default_target()
    if target.exists():
        from assistant.capabilities.settings import envaudit
        audit = envaudit.audit(target)

    items: Optional[List[Dict[str, Any]]] = None
    inbox_error: Optional[str] = None
    if not args.no_inbox:
        try:
            from .inbox import build_inbox
            items = build_inbox().items()
        except Exception as exc:
            inbox_error = f"{type(exc).__name__}: {exc}"

    history = hist.load()
    report = observe(
        history, audit, items, inbox_error=inbox_error,
        history_errors=hist.invalid_reasons)
    if record_error:
        report["skipped"].append({
            "source": "history recording",
            "reason": record_error,
        })

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("\n".join(render(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
