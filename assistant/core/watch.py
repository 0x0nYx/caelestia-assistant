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
import os
import statistics
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
# Live probes (read-only; sysfs root injectable for tests).
# ---------------------------------------------------------------------------

def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_battery(root: str = "/sys/class/power_supply") -> Optional[Dict[str, Any]]:
    """{"pct": float, "charging": bool} from the first battery, else None."""
    base = Path(root)
    try:
        bats = sorted(p for p in base.iterdir() if p.name.startswith("BAT"))
    except OSError:
        return None
    for bat in bats:
        raw = _read(bat / "capacity")
        if raw is None:
            continue
        try:
            pct = float(raw)
        except ValueError:
            continue
        status = (_read(bat / "status") or "").lower()
        return {"pct": pct, "charging": status in ("charging", "full")}
    return None


def read_thermal(root: str = "/sys/class/thermal") -> Optional[float]:
    """Hottest thermal zone in millidegrees C, else None."""
    base = Path(root)
    try:
        zones = sorted(p for p in base.iterdir() if p.name.startswith("thermal_zone"))
    except OSError:
        return None
    temps: List[float] = []
    for zone in zones:
        raw = _read(zone / "temp")
        try:
            if raw is not None:
                temps.append(float(raw))
        except ValueError:
            pass
    return max(temps) if temps else None


# ---------------------------------------------------------------------------
# History: the assistant's own bounded sample file.
# ---------------------------------------------------------------------------

def default_history_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "caelestia-assistant" / "watch-history.json"


class History:
    """Bounded list of {"t": epoch_s, "bat": pct|None, "chg": bool, "temp": mc|None}."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else default_history_path()

    def load(self) -> List[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = data.get("samples") if isinstance(data, dict) else None
        return [r for r in (rows or []) if isinstance(r, dict) and "t" in r]

    def append(self, sample: Dict[str, Any]) -> None:
        rows = (self.load() + [sample])[-MAX_SAMPLES:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"samples": rows}), encoding="utf-8")
        os.replace(tmp, self.path)


def regular_series(samples: Sequence[Dict[str, Any]], field: str,
                   min_points: int = power_advisor.MIN_POINTS
                   ) -> Tuple[Optional[List[float]], float, str]:
    """(values, sample_minutes, reason). ``values`` is None when the history
    cannot honestly feed a uniform-spacing forecaster. Only the trailing run
    of samples with the same charging state is used for battery."""
    rows = [r for r in samples if r.get(field) is not None]
    if field == "bat" and rows:
        flag = bool(rows[-1].get("chg"))
        run: List[Dict[str, Any]] = []
        for r in reversed(rows):
            if bool(r.get("chg")) != flag:
                break
            run.append(r)
        rows = list(reversed(run))
    if len(rows) < min_points:
        return None, 0.0, (f"{field}: {len(rows)} usable sample(s), need "
                           f">= {min_points} (run `watch --record` on a timer)")
    gaps = [rows[i + 1]["t"] - rows[i]["t"] for i in range(len(rows) - 1)]
    if min(gaps) <= 0:
        return None, 0.0, f"{field}: history timestamps are not increasing"
    if max(gaps) / min(gaps) > MAX_IRREGULARITY:
        return None, 0.0, (f"{field}: samples are irregularly spaced "
                           f"({min(gaps) / 60:.0f}-{max(gaps) / 60:.0f} min); "
                           "refusing to forecast on non-uniform data")
    minutes = statistics.median(gaps) / 60.0
    return [float(r[field]) for r in rows], minutes, ""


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


def config_observations(audit: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for check in audit.get("checks", []):
        sev = check.get("severity")
        if sev not in (CRITICAL, WARN):
            continue
        # a shell that has never been customised has no shell.json: normal
        if check.get("check") == "config-readable" and "does not exist" in str(
                check.get("detail", "")):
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
    return _obs("decisions", INFO,
                f"{n} decision{'s' if n != 1 else ''} waiting on you",
                f"highest ranked: {label}",
                "run `caelestia-assist inbox list` to review; nothing is "
                "decided without you", "inbox.Inbox.items")


def observe(history: Sequence[Dict[str, Any]] = (),
            audit: Optional[Dict[str, Any]] = None,
            inbox_items: Optional[Sequence[Dict[str, Any]]] = None
            ) -> Dict[str, Any]:
    """Pure assembler: engine outputs in, ranked report out."""
    observations: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []

    for field, label, advisor in (("bat", "battery", power_advisor.advise_battery),
                                  ("temp", "thermal", power_advisor.advise_thermal)):
        values, minutes, reason = regular_series(history, field)
        if values is None:
            skipped.append({"source": label, "reason": reason})
            continue
        try:
            adv = advisor(values, sample_minutes=minutes)
        except ValueError as exc:  # out-of-range sample: refuse, don't clamp
            skipped.append({"source": label, "reason": str(exc)})
            continue
        if not adv.get("available"):
            skipped.append({"source": label, "reason": str(adv.get("reason"))})
            continue
        fn = battery_observation if label == "battery" else thermal_observation
        found = fn(adv)
        if found:
            observations.append(found)

    if audit is not None:
        observations.extend(config_observations(audit))
    if inbox_items is not None:
        found = inbox_observation(inbox_items)
        if found:
            observations.append(found)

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
        lines = [f"{len(obs)} thing(s) I noticed (read-only; nothing was changed):"]
        for o in obs:
            lines.append(f"  [{o['severity']:<8}] {o['headline']}")
            lines.append(f"             {o['detail']}")
            if o.get("suggested"):
                lines.append(f"             {o['suggested']}")
    for s in report.get("skipped", []):
        lines.append(f"  (not checked: {s['source']} \u2014 {s['reason']})")
    return lines


def _default_target() -> Path:
    from assistant.capabilities.settings.cli import default_target
    return default_target()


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
    if args.record:
        bat = read_battery()
        temp = read_thermal()
        if bat is None and temp is None:
            print("watch: no battery or thermal sensor found; nothing recorded")
        else:
            hist.append({"t": int(time.time()),
                         "bat": bat["pct"] if bat else None,
                         "chg": bool(bat and bat["charging"]),
                         "temp": temp})

    audit = None
    target = Path(args.file) if args.file else _default_target()
    if target.exists():
        from assistant.capabilities.settings import envaudit
        audit = envaudit.audit(target)

    items: Optional[List[Dict[str, Any]]] = None
    if not args.no_inbox:
        try:
            from .inbox import _build
            items = _build(None, None, None).items()
        except Exception:  # an unreadable ledger must not break the pass
            items = None

    report = observe(hist.load(), audit, items)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("\n".join(render(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
