"""core.watch — the proactive, read-only pass.

Pins: the engines' outputs become observations only past the stated
thresholds; thin / irregular history ABSTAINS with a reason instead of
guessing; a quiet machine says so; the only possible write is the
assistant's own history file behind --record; shell.json is never touched.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from assistant import fixtures
from assistant.core import context, watch

T0 = 1_800_000_000


def samples(bat=None, temp=None, chg=False, step=1800, start=T0):
    n = len(bat if bat is not None else temp)
    return [{"t": start + i * step,
             "bat": None if bat is None else bat[i],
             "chg": chg,
             "temp": None if temp is None else temp[i]} for i in range(n)]


class ProbeTests(unittest.TestCase):
    def _tree(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return fixtures.telemetry_tree(tmp.name, **kwargs)

    def test_battery_probe_uses_shared_telemetry_and_full_means_charging(self):
        tree = self._tree(
            batteries={"BAT0": 73},
            battery_status={"BAT0": "Discharging"})
        self.assertEqual(
            watch.read_battery(tree["battery_globs"][0]),
            {"pct": 73.0, "charging": False})
        legacy_root = str(Path(tree["sys"]) / "class" / "power_supply")
        self.assertEqual(
            watch.read_battery(legacy_root),
            {"pct": 73.0, "charging": False})

        full = self._tree(
            batteries={"BAT0": 99},
            battery_status={"BAT0": "Full"})
        self.assertEqual(
            watch.read_battery(full["battery_globs"][0]),
            {"pct": 99.0, "charging": True})

    def test_probes_degrade_to_none(self):
        self.assertIsNone(watch.read_battery("/nonexistent/*/capacity"))
        self.assertIsNone(watch.read_thermal("/nonexistent/*/temp"))
        tree = self._tree(batteries={"BAT0": 73})
        capacity = Path(tree["battery_globs"][0].replace("*", "BAT0"))
        capacity.write_text("not-a-number\n", encoding="utf-8")
        self.assertIsNone(watch.read_battery(tree["battery_globs"][0]))

    def test_thermal_probe_takes_the_hottest_zone(self):
        tree = self._tree(thermal_zones={
            "thermal_zone0": 51000,
            "thermal_zone1": 67500,
            "thermal_zone2": "oops",
        })
        self.assertEqual(watch.read_thermal(tree["thermal_globs"][0]), 67500.0)





class HistoryTests(unittest.TestCase):
    def test_bounded_and_atomic(self):
        path = Path(tempfile.mkdtemp()) / "sub" / "h.json"
        h = watch.History(path)
        self.assertEqual(h.load(), [])
        for i in range(watch.MAX_SAMPLES + 10):
            h.append({"t": T0 + i, "bat": 50.0, "chg": False, "temp": None})
        rows = h.load()
        self.assertEqual(len(rows), watch.MAX_SAMPLES)
        self.assertEqual(rows[-1]["t"], T0 + watch.MAX_SAMPLES + 9)
        self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_corrupt_file_reads_as_empty_with_reason(self):
        path = Path(tempfile.mkdtemp()) / "h.json"
        path.write_text("{not json", encoding="utf-8")
        history = watch.History(path)
        self.assertEqual(history.load(), [])
        self.assertEqual(history.invalid_reasons[0]["source"], "history")

    def test_malformed_numeric_history_is_ignored_with_reason(self):
        path = Path(tempfile.mkdtemp()) / "h.json"
        path.write_text(json.dumps({"samples": [
            {"t": T0, "bat": 80, "chg": False, "temp": 50000},
            {"t": T0 + 1800, "bat": "eighty", "chg": False, "temp": 51000},
            {"t": T0 + 3600, "bat": 76, "chg": False, "temp": 52000},
            {"t": T0 + 5400, "bat": 74, "chg": False, "temp": 53000},
        ]}), encoding="utf-8")
        history = watch.History(path)
        rows = history.load()
        self.assertIsNone(rows[1]["bat"])
        self.assertTrue(any(item["source"] == "battery"
                            for item in history.invalid_reasons))
        values, _, reason = watch.regular_series(rows, "bat")
        self.assertIsNone(values)
        self.assertIn("usable sample", reason)


class RegularSeriesTests(unittest.TestCase):
    def test_uniform_series_ok_and_minutes_from_median_gap(self):
        vals, minutes, reason = watch.regular_series(samples(bat=[90, 88, 86, 84]), "bat")
        self.assertEqual(vals, [90.0, 88.0, 86.0, 84.0])
        self.assertEqual(minutes, 30.0)
        self.assertEqual(reason, "")

    def test_thin_history_abstains_with_reason(self):
        vals, _, reason = watch.regular_series(samples(bat=[90, 88]), "bat")
        self.assertIsNone(vals)
        self.assertIn("need >= 4", reason)

    def test_irregular_spacing_is_refused(self):
        rows = samples(bat=[90, 88, 86, 84, 82])
        rows[-1]["t"] += 20 * 3600  # one huge gap
        vals, _, reason = watch.regular_series(rows, "bat")
        self.assertIsNone(vals)
        self.assertIn("irregularly spaced", reason)

    def test_only_the_trailing_same_charging_run_is_used(self):
        rows = samples(bat=[20, 40, 60, 80, 78, 76, 74, 72])
        for r in rows[:4]:
            r["chg"] = True
        vals, _, _ = watch.regular_series(rows, "bat")
        self.assertEqual(vals, [78.0, 76.0, 74.0, 72.0])


class ObserveTests(unittest.TestCase):
    def test_fast_drain_is_critical_with_inert_suggestion(self):
        # ~10 %/30 min from 40 % -> about an hour to 20 %
        rep = watch.observe(samples(bat=[70, 60, 50, 40]))
        obs = [o for o in rep["observations"] if o["kind"] == "battery"]
        self.assertEqual(len(obs), 1)
        self.assertIn(obs[0]["severity"], (watch.WARN, watch.CRITICAL))
        self.assertTrue(rep["attention"])
        self.assertIn("SUGGESTED_NOT_EXECUTED", obs[0]["suggested"])

    def test_slow_drain_and_charging_stay_quiet(self):
        rep = watch.observe(samples(bat=[90, 89.5, 89, 88.5]))
        self.assertEqual(rep["observations"], [])
        self.assertFalse(rep["attention"])
        rep = watch.observe(samples(bat=[40, 50, 60, 70], chg=True))
        self.assertEqual(rep["observations"], [])

    def test_running_hot_is_critical(self):
        rep = watch.observe(samples(temp=[88000, 89000, 90000, 91000], step=300))
        obs = [o for o in rep["observations"] if o["kind"] == "thermal"]
        self.assertEqual(obs[0]["severity"], watch.CRITICAL)

    def test_cool_and_flat_is_quiet(self):
        rep = watch.observe(samples(temp=[50000, 50100, 49900, 50050], step=300))
        self.assertEqual(rep["observations"], [])

    def test_out_of_range_sample_is_skipped_not_clamped(self):
        rep = watch.observe(samples(bat=[90, 88, 150, 84]))
        self.assertEqual(rep["observations"], [])
        self.assertTrue(any(s["source"] == "battery" for s in rep["skipped"]))

    def test_config_findings_filtered_and_ranked(self):
        audit = {"checks": [
            {"check": "config-lint", "severity": "INFO", "detail": "fine"},
            {"check": "config-lint", "severity": "WARN", "detail": "unknown key x"},
            {"check": "snapshot-fresh", "severity": "CRITICAL", "detail": "bad hash"},
            {"check": "config-readable", "severity": "CRITICAL",
             "detail": "the target file does not exist yet"},
        ]}
        rep = watch.observe(audit=audit)
        sev = [o["severity"] for o in rep["observations"]]
        self.assertEqual(sev, [watch.CRITICAL, watch.CRITICAL, watch.WARN])
        self.assertTrue(rep["attention"])
        self.assertTrue(any(o["headline"] == "config: config-readable"
                            for o in rep["observations"]))

    def test_inbox_is_informational_only(self):
        rep = watch.observe(inbox_items=[{"id": "ledger:1", "title": "tighten bar"},
                                         {"id": "ledger:2"}])
        self.assertEqual(rep["observations"][0]["severity"], watch.INFO)
        self.assertIn("2 decisions", rep["observations"][0]["headline"])
        self.assertFalse(rep["attention"])
        self.assertEqual(watch.observe(inbox_items=[])["observations"], [])

    def test_inbox_failure_is_reported_as_a_skipped_check(self):
        report = watch.observe(inbox_error="OSError: unreadable ledger")
        self.assertTrue(any(
            item["source"] == "inbox" and "unreadable ledger" in item["reason"]
            for item in report["skipped"]))

    def test_ordering_is_severity_first(self):
        rep = watch.observe(
            samples(temp=[88000, 89000, 90000, 91000], step=300),
            audit={"checks": [{"check": "config-lint", "severity": "WARN", "detail": "w"}]},
            inbox_items=[{"id": "x"}])
        self.assertEqual([o["severity"] for o in rep["observations"]],
                         [watch.CRITICAL, watch.WARN, watch.INFO])

    def test_observe_is_deterministic(self):
        h = samples(bat=[70, 60, 50, 40])
        self.assertEqual(json.dumps(watch.observe(h), sort_keys=True),
                         json.dumps(watch.observe(h), sort_keys=True))


class RenderTests(unittest.TestCase):
    def test_quiet_machine_says_so_and_explains_skips(self):
        lines = watch.render(watch.observe([]))
        self.assertEqual(lines[0], "nothing needs your attention.")
        self.assertTrue(any("not checked: battery" in l for l in lines))

    def test_findings_render_with_suggestion_and_singular_form(self):
        text = "\n".join(watch.render(watch.observe(samples(bat=[70, 60, 50, 40]))))
        self.assertIn("1 thing I noticed", text)
        self.assertIn("SUGGESTED_NOT_EXECUTED", text)


class CliTests(unittest.TestCase):
    def _run(self, args, env=None):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out):
            code = watch.main(args)
        return code, out.getvalue()

    def test_default_pass_writes_nothing(self):
        state = tempfile.mkdtemp()
        hist = Path(state) / "h.json"
        code, out = self._run(["--history", str(hist), "--no-inbox",
                               "--file", str(Path(state) / "absent.json")])
        self.assertEqual(code, 0)
        self.assertIn("nothing needs your attention", out)
        self.assertEqual(list(Path(state).iterdir()), [])

    def test_record_appends_only_to_the_history_file(self):
        state = Path(tempfile.mkdtemp())
        cfg = state / "shell.json"
        cfg.write_text('{"bar": {"scale": 1.0}}')
        before = hashlib.sha256(cfg.read_bytes()).hexdigest()
        hist = state / "h.json"
        with mock.patch.object(watch, "read_battery",
                               return_value={"pct": 61.0, "charging": False}), \
                mock.patch.object(watch, "read_thermal", return_value=55000.0):
            code, _ = self._run(["--record", "--history", str(hist), "--no-inbox",
                                 "--file", str(cfg)])
        self.assertEqual(code, 0)
        rows = json.loads(hist.read_text())["samples"]
        self.assertEqual((rows[0]["bat"], rows[0]["temp"]), (61.0, 55000.0))
        self.assertEqual(hashlib.sha256(cfg.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in state.iterdir()), ["h.json", "shell.json"])

    def test_record_without_sensors_records_nothing(self):
        hist = Path(tempfile.mkdtemp()) / "h.json"
        with mock.patch.object(watch, "read_battery", return_value=None), \
                mock.patch.object(watch, "read_thermal", return_value=None):
            _, out = self._run(["--record", "--history", str(hist), "--no-inbox",
                                "--file", "/nonexistent/shell.json"])
        self.assertIn("no battery or thermal sensor", out)
        self.assertFalse(hist.exists())

    def test_record_failure_does_not_abort_the_watch_pass(self):
        hist = Path(tempfile.mkdtemp()) / "h.json"
        with mock.patch.object(watch, "read_battery",
                               return_value={"pct": 61.0, "charging": False}), \
                mock.patch.object(watch, "read_thermal", return_value=55000.0), \
                mock.patch.object(Path, "mkdir", side_effect=OSError("read-only")):
            code, out = self._run(["--record", "--history", str(hist), "--no-inbox",
                                   "--file", "/nonexistent/shell.json"])
        self.assertEqual(code, 0)
        self.assertIn("history recording", out)
        self.assertIn("read-only", out)

    def test_cli_reports_malformed_history_instead_of_crashing(self):
        hist = Path(tempfile.mkdtemp()) / "h.json"
        hist.write_text(json.dumps({"samples": [
            {"t": T0, "bat": "eighty", "chg": False, "temp": None},
        ]}), encoding="utf-8")
        code, out = self._run(["--history", str(hist), "--no-inbox",
                               "--file", "/nonexistent/shell.json"])
        self.assertEqual(code, 0)
        self.assertIn("invalid battery percentage", out)

    def test_cli_reports_inbox_failure(self):
        from assistant.core import inbox
        with mock.patch.object(inbox, "build_inbox",
                               side_effect=OSError("ledger unreadable")):
            code, out = self._run(["--history",
                                   str(Path(tempfile.mkdtemp()) / "h.json"),
                                   "--file", "/nonexistent/shell.json"])
        self.assertEqual(code, 0)
        self.assertIn("not checked: inbox", out)
        self.assertIn("ledger unreadable", out)

    def test_json_shape_and_end_to_end_alert(self):
        hist = Path(tempfile.mkdtemp()) / "h.json"
        watch.History(hist)  # path only
        for row in samples(bat=[70, 60, 50, 40]):
            watch.History(hist).append(row)
        code, out = self._run(["--json", "--history", str(hist), "--no-inbox",
                               "--file", "/nonexistent/shell.json"])
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(set(data), {"observations", "skipped", "attention"})
        self.assertTrue(data["attention"])

    def test_hub_routes_the_verb(self):
        from assistant import hub
        self.assertIn("watch", hub.ROUTES)


if __name__ == "__main__":
    unittest.main()


class TestSystemBatteryAndHistorySafety(unittest.TestCase):
    def test_peripheral_battery_is_ignored_by_both_readers(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse = Path(tmp) / "hidpp_battery_0"
            mouse.mkdir()
            (mouse / "capacity").write_text("15", encoding="utf-8")
            (mouse / "scope").write_text("Device\n", encoding="utf-8")
            self.assertIsNone(watch.read_battery(tmp))
            self.assertIsNone(context.read_power_state(tmp + "/*"))

            system = Path(tmp) / "CMB0"
            system.mkdir()
            (system / "capacity").write_text("80", encoding="utf-8")
            self.assertEqual(watch.read_battery(tmp)["pct"], 80.0)
            self.assertEqual(context.read_power_state(tmp + "/*")["percent"], 80.0)

    def test_record_keeps_a_copy_of_a_corrupt_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watch-history.json"
            path.write_text('{"samples": [', encoding="utf-8")
            history = watch.History(path)
            notice = history.append({"t": 2, "bat": 49, "chg": False, "temp": None})
            self.assertIn("was kept as", notice)
            backups = list(Path(tmp).glob("watch-history.json.corrupt-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), '{"samples": [')
            self.assertEqual(len(history.load()), 1)
            self.assertIsNone(history.append({"t": 3, "bat": 48, "chg": False, "temp": None}))
