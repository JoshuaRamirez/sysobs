"""Stall detection: the heartbeat's classes, the system's reports read as evidence, the backfill.

Stalls are simulated with injected clocks; one test stops its own child process with SIGSTOP.
Nothing here loads or freezes the machine. python3 -m unittest tests.test_stalls
"""
import contextlib
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "bin" / "sysobs"


def load(home):
    os.environ["SYSOBS_HOME"] = home
    loader = importlib.machinery.SourceFileLoader("sysobs_stalls_t", str(SRC))
    spec = importlib.util.spec_from_loader("sysobs_stalls_t", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Clock:
    """Three clocks the test moves by hand: wall, awake, continuous."""

    def __init__(self, wall=1_800_000_000.0, up=5000.0):
        self.t = [wall, up, up]

    def __call__(self):
        return tuple(self.t)

    def tick(self, awake, asleep=0.0, wall_step=0.0):
        self.t = [self.t[0] + awake + asleep + wall_step, self.t[1] + awake, self.t[2] + awake + asleep]


SAMPLE = {"load": [9.5, 4.0, 2.0], "cores": 8,
          "procs": [[1, 0, 0.1, 100, 5000, "/sbin/launchd"], [77, 1, 250.0, 900, 60, "/usr/bin/heavy --x"],
                    [78, 1, 12.0, 300, 60, "/usr/bin/light"]]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = load(self.tmp.name)
        self.root = Path(self.tmp.name) / "stalls"
        self.clock = Clock()
        self.samples = []

    def tearDown(self):
        self.tmp.cleanup()

    def beat(self, boot="BOOT-A", wake=None, **kw):
        def sample(note):
            self.samples.append(note)
            return SAMPLE
        return self.m.Heartbeat(1.0, late=5.0, root=self.root, clocks=self.clock, boot=lambda: boot,
                                sample=sample, wake=lambda: wake, report_dirs=(), **kw)

    def log(self):
        return self.m._ndjson_read(self.root / self.m.STALL_LOG)


class Classes(Base):
    def test_the_numbers(self):
        c = self.m.classify_beat
        self.assertEqual(c(1.0, 1.0, 1.0, 1.0, 5.0)[0], "")
        self.assertEqual(c(5.9, 5.9, 5.9, 1.0, 5.0)[0], "", "4.9 s late is inside the threshold")
        self.assertEqual(c(9.0, 9.0, 9.0, 1.0, 5.0), ("stall", {"late_s": 8.0}))
        self.assertEqual(c(3601.0, 1.0, 3601.0, 1.0, 5.0)[0], "sleep")
        self.assertEqual(c(121.0, 1.0, 1.0, 1.0, 5.0), ("clock-change", {"late_s": 0.0, "clock_step_s": 120.0}))
        self.assertEqual(c(-59.0, 1.0, 1.0, 1.0, 5.0)[0], "clock-change", "set back")
        cls, facts = c(309.0, 9.0, 9.0, 1.0, 5.0)
        self.assertEqual((cls, facts["clock_step_s"]), ("stall", 300.0), "a stall stays a stall when the clock also moved")

    def test_a_late_beat_is_a_stall_record_with_what_was_heaviest(self):
        hb = self.beat()
        hb.start()
        for _ in range(30):
            self.clock.tick(1.0)
            self.assertIsNone(hb.beat())
        self.assertEqual(self.samples, [], "no ps on an ordinary beat")
        self.assertEqual(self.log(), [])
        end_due = self.clock.t[0] + 1.0
        self.clock.tick(43.0)                                   # 42 s late
        rec = hb.beat()
        self.assertEqual(rec["class"], "stall")
        self.assertEqual(rec["late_s"], 42.0)
        self.assertEqual(rec["seconds"], 42.0)
        self.assertEqual(rec["start"], self.m._iso_ms(end_due))
        self.assertEqual(rec["load"], [9.5, 4.0, 2.0])
        self.assertEqual(rec["top"][0]["command"], "/usr/bin/heavy --x")
        self.assertEqual(len(self.samples), 1, "one ps, at recovery")
        self.assertEqual([r["class"] for r in self.log()], ["stall"])
        self.clock.tick(1.0)
        self.assertIsNone(hb.beat(), "the beat after recovery is an ordinary one")

    def test_a_sleep_is_not_a_stall(self):
        hb = self.beat()
        hb.start()
        self.clock.tick(1.0, asleep=7200.0)
        rec = hb.beat()
        self.assertEqual(rec["class"], "sleep")
        self.assertEqual(rec["asleep_s"], 7200.0)
        self.assertEqual(self.samples, [])
        self.assertNotIn("stall", [r["class"] for r in self.log()])

    def test_the_wake_time_is_a_second_witness_to_a_sleep(self):
        # both clocks advanced alike (as if the continuous clock failed us), but the kernel says it woke
        hb = self.beat(wake=self.clock.t[0] + 600.0)
        hb.start()
        self.clock.tick(900.0)
        self.assertEqual(hb.beat()["class"], "sleep")

    def test_a_clock_step_is_not_a_stall(self):
        hb = self.beat()
        hb.start()
        for step in (3600.0, -3600.0):
            self.clock.tick(1.0, wall_step=step)
            rec = hb.beat()
            self.assertEqual((rec["class"], rec["clock_step_s"]), ("clock-change", step))
        self.assertEqual(self.samples, [])
        self.assertEqual([r["class"] for r in self.log()], ["clock-change", "clock-change"])

    def test_a_restart_is_not_a_stall(self):
        hb = self.beat(boot="BOOT-A")
        hb.start()
        for _ in range(12):
            self.clock.tick(1.0)
            hb.beat()
        last_written = json.loads((self.root / self.m.BEAT_STATE).read_text())["wall"]
        # the Mac goes down without a clean stop and comes back 15 minutes later, uptime starting again
        self.clock.t = [self.clock.t[0] + 889.0, 40.0, 40.0]
        rec = self.beat(boot="BOOT-B").start()
        self.assertEqual(rec["class"], "restart")
        self.assertFalse(rec["clean_stop"])
        self.assertEqual(rec["start"], self.m._iso_ms(last_written))
        self.assertIn("no clean stop", rec["detail"])
        self.assertEqual([r["class"] for r in self.log()], ["restart"])
        self.assertEqual(self.samples, [])

    def test_a_clean_shutdown_is_a_restart_marked_clean(self):
        hb = self.beat(boot="BOOT-A")
        hb.start()
        self.clock.tick(1.0)
        hb.beat()
        hb.stop()
        self.clock.t = [self.clock.t[0] + 300.0, 20.0, 20.0]
        rec = self.beat(boot="BOOT-B").start()
        self.assertEqual((rec["class"], rec["clean_stop"]), ("restart", True))

    def test_procwatch_restarted_on_the_same_boot_is_detector_down(self):
        hb = self.beat()
        hb.start()
        hb.mark_stopped()
        self.clock.tick(2.0)
        self.assertIsNone(self.beat().start(), "a quick restart of the job is nothing")
        self.clock.tick(120.0)
        rec = self.beat().start()
        self.assertEqual(rec["class"], "detector-down")

    def test_one_recovery_sample_a_minute(self):
        hb = self.beat()
        hb.start()
        for _ in range(4):
            self.clock.tick(8.0)
            self.assertEqual(hb.beat()["class"], "stall")
        self.assertEqual(len(self.samples), 1)
        self.assertIn("sample_skipped", self.log()[-1])
        self.clock.tick(70.0)
        hb.beat()
        self.assertEqual(len(self.samples), 2)

    def test_a_failing_recovery_sample_still_leaves_the_record(self):
        def boom(note):
            raise OSError("ps gone")
        hb = self.m.Heartbeat(1.0, late=5.0, root=self.root, clocks=self.clock, boot=lambda: "B",
                              sample=boom, wake=lambda: None, report_dirs=())
        hb.start()
        self.clock.tick(20.0)
        rec = hb.beat()
        self.assertEqual(rec["class"], "stall")
        self.assertIn("ps gone", rec["sample_error"])

    def test_guard_swallows_a_heartbeat_failure(self):
        hb = self.beat()

        def boom():
            raise RuntimeError("x")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(hb.guard(boom))
            self.assertIsNone(hb.guard(boom))
        self.assertTrue(hb.failed)
        self.assertEqual(err.getvalue().count("heartbeat"), 1, "said once")


class Cost(Base):
    def test_the_files_stay_small(self):
        m = self.m
        hb = self.beat()
        hb.start()
        for _ in range(2 * 3600 + 5):                           # two hours of one-second beats
            self.clock.tick(1.0)
            hb.beat()
        self.assertEqual((self.root / m.BEAT_STATE).stat().st_size, m.BEAT_STATE_BYTES)
        lines = m._ndjson_read(self.root / m.BEAT_LOG)
        self.assertEqual(len(lines), 2, "one line of the lateness distribution an hour")
        self.assertEqual(lines[0]["beats"], 3600)
        self.assertEqual(lines[0]["late_ms"]["<=1ms"], 3600)
        self.assertLess((self.root / m.BEAT_LOG).stat().st_size / 2, 600, "bytes an hour")
        self.assertFalse((self.root / m.STALL_LOG).exists(), "no stall, no stall log")

    def test_the_distribution_counts_lateness(self):
        hb = self.beat()
        hb.start()
        for late in (0.0, 0.004, 0.3, 3.0, 9.0):
            self.clock.tick(1.0 + late)
            hb.beat()
        d = hb.distribution(self.clock.t[0])
        self.assertEqual(d["beats"], 5)
        self.assertEqual((d["late_ms"]["<=1ms"], d["late_ms"]["<=5ms"], d["late_ms"]["<=500ms"],
                          d["late_ms"]["<=5000ms"], d["late_ms"][">5000ms"]), (1, 1, 1, 1, 1))
        self.assertEqual(d["gaps"], {"stall": 1})
        self.assertEqual(d["late_ms_max"], 9000.0)

    def test_a_log_past_its_size_is_rotated(self):
        m = self.m
        p = self.root / m.STALL_LOG
        self.root.mkdir(parents=True)
        p.write_text("x" * (m.STALL_ROTATE_BYTES + 1) + "\n")
        m._stall_append(p, {"class": "stall"})
        self.assertLess(p.stat().st_size, 100)
        self.assertTrue(p.with_name(p.name + ".1").exists())


IPS_WS = ('{"app_name":"WindowServer","timestamp":"2026-12-21 19:30:50.00 -0700","bug_type":"309","name":"WindowServer"}\n'
          + json.dumps({"captureTime": "2026-12-21 19:29:43.2082 -0700", "procName": "WindowServer", "pid": 410,
                        "termination": {"namespace": "WATCHDOG", "details": [
                            "checkin with service: WindowServer (0 induced crashes) returned not alive with context:",
                            "unresponsive dispatch queue(s): com.apple.WindowServer.HIDEvents(tid:1) "
                            "unresponsive work processor(s): WindowServer main thread",
                            "40 seconds since last successful checkin, 17436 total successful checkins since 174402 seconds ago"]}},
                       indent=2))
IPS_CRASH = ('{"app_name":"zsh","timestamp":"2026-12-18 10:47:59.00 -0700","bug_type":"309"}\n'
             + json.dumps({"captureTime": "2026-12-18 10:47:59.0000 -0700", "procName": "zsh",
                           "termination": {"namespace": "SIGNAL"}}))
SPIN = """Date/Time:        2026-12-21 19:27:43.162 -0700
End time:         2026-12-21 19:27:48.720 -0700
OS Version:       Mac OS X 26.6.2 (Build 25G83)
Reason:           (1 monitored services unresponsive): checkin with service: logd (0 induced crashes) returned not alive with context: unresponsive dispatch queue(s): com.apple.firehose.io-wl(tid:2)  40 seconds since last successful checkin, 17417 total successful checkins

Command:          logd
Path:             /usr/libexec/logd

Event:            service process watchdog
Duration:         5.56s
"""
HANG = """Date/Time:        2026-12-22 11:54:00.803 -0700
End time:         2026-12-22 12:03:45.435 -0700
OS Version:       macOS 26.6.2 (Build 25G83)

Command:          iTerm2
Path:             /Applications/iTerm.app/Contents/MacOS/iTerm2

Event:            hang
Duration:         584.63s
"""
PANIC = ('{"bug_type":"210","timestamp":"2026-12-19 19:02:30.00 -0700","os_version":"macOS 26.6.2 (25G83)"}\n'
         '{\n  "product" : "Mac16,5",\n  "panicString" : "panic(cpu 0 caller 0xfffffe004a260324): userspace watchdog timeout: '
         'no successful checkins from WindowServer (2 induced crashes) in 120 seconds\\nservice returned not alive"\n}\n')
RESET = ('{"bug_type":"115","timestamp":"2026-12-19 19:02:38.00 -0700","name":"Reset count"}\n'
         "Date: 2026-12-19 19:02:38.19 -0700\nReset count: 1\nBoot faults: wdog,reset_in_1 timeout\n")


class Reports(Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name) / "DiagnosticReports"
        self.dir.mkdir()
        for name, text in (("WindowServer-2026-12-21-193050.000.ips", IPS_WS),
                           ("zsh-2026-12-18-104759.ips", IPS_CRASH),
                           ("logd_2026-12-21-193017_Mac.userspace_watchdog_timeout.spin", SPIN),
                           ("iTerm2_2026-12-22-120420_Mac.hang", HANG),
                           ("panic-full-2026-12-19-190230.0002.panic", PANIC),
                           ("ResetCounter-2026-12-19-190238.diag", RESET),
                           ("SC2_2026-12-21-182210_Mac.cpu_resource.diag", "Date/Time: 2026-12-21 18:22:10.000 -0700\n"),
                           ("broken.ips", '{"x":1}\n{"termination": "WATCHDOG" not json')):
            (self.dir / name).write_text(text)

    def test_each_report_kind(self):
        m = self.m
        by = {r["report"].split("_")[0].split("-")[0]: r for r in m.reports_scan([self.dir])}
        self.assertEqual(sorted(by), ["ResetCounter", "WindowServer", "iTerm2", "logd", "panic"],
                         "an ordinary crash, a cpu report and an unreadable report are not evidence")
        ws = by["WindowServer"]
        self.assertEqual((ws["class"], ws["seconds"], ws["process"]), ("ui-freeze", 40.0, "WindowServer"))
        self.assertEqual(ws["end"], "2026-12-22T02:29:43.208Z")
        self.assertEqual(ws["start"], "2026-12-22T02:29:03.208Z")
        self.assertIn("WindowServer main thread 40 seconds since last successful checkin", ws["detail"])
        self.assertNotIn("total successful", ws["detail"])
        self.assertEqual((by["logd"]["class"], by["logd"]["start"]), ("watchdog", "2026-12-22T02:27:03.162Z"))
        self.assertEqual((by["iTerm2"]["class"], round(by["iTerm2"]["seconds"])), ("app-hang", 585))
        self.assertEqual(by["panic"]["class"], "panic")
        self.assertIn("userspace watchdog timeout: no successful checkins from WindowServer", by["panic"]["detail"])
        self.assertNotIn("caller 0x", by["panic"]["detail"])
        self.assertEqual(by["ResetCounter"]["class"], "reset")
        self.assertIn("wdog", by["ResetCounter"]["detail"])

    def test_the_heartbeat_logs_each_report_once(self):
        hb = self.m.Heartbeat(1.0, root=self.root, clocks=self.clock, boot=lambda: "B",
                              sample=lambda n: SAMPLE, wake=lambda: None, report_dirs=(self.dir,))
        hb.start()
        self.assertEqual(len(self.log()), 5)
        self.assertEqual(hb.reports(), [], "the folder did not change")
        (self.dir / "Chrome_2026-12-23-010101_Mac.hang").write_text(HANG)
        os.utime(self.dir, (time.time() + 5, time.time() + 5))
        self.assertEqual([r["class"] for r in hb.reports()], ["app-hang"])
        # a new run reads what is already logged and adds nothing
        hb2 = self.m.Heartbeat(1.0, root=self.root, clocks=self.clock, boot=lambda: "B",
                               sample=lambda n: SAMPLE, wake=lambda: None, report_dirs=(self.dir,))
        hb2.start()
        self.assertEqual(len(self.log()), 6)

    def test_the_window_server_starting_again_is_recorded(self):
        hb = self.beat()
        hb.start()
        ev = [{"ts": "2026-12-22T02:29:42.000Z", "event": "start", "pid": 44428,
               "exe": "/System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/Resources/WindowServer"},
              {"ts": "2026-12-22T02:29:42.000Z", "event": "exit", "pid": 410, "exe": "/x/WindowServer"},
              {"ts": "2026-12-22T02:29:43.000Z", "event": "start", "pid": 5, "exe": "/bin/ls"}]
        out = hb.note_events(ev)
        self.assertEqual([(r["class"], r["source"], r["pid"]) for r in out], [("ui-restart", "procwatch", 44428)])

    def test_the_command_lists_them_with_the_evidence_joined(self):
        m = self.m
        m.REPORT_DIRS = (self.dir,)
        hb = self.beat(boot="BOOT-A")
        self.clock.t[0] = m._epoch("2026-12-20T01:48:52.000Z")
        hb.start()
        self.clock.t = [m._epoch("2026-12-20T02:03:42.000Z"), 30.0, 30.0]
        self.beat(boot="BOOT-B").start()
        recs = m.stalls_collect(m._epoch("2026-12-15T00:00:00.000Z"))
        restart = [r for r in recs if r["class"] == "restart"][0]
        self.assertEqual(len(restart["evidence"]), 2)
        self.assertTrue(restart["evidence"][0].startswith("panic: kernel panic"))
        self.assertEqual(len([r for r in recs if r.get("report")]), 5, "reports not yet logged are read from the folder")
        self.assertEqual(recs, sorted(recs, key=lambda r: (r["start"], r["end"])))


def light_file(m, root, samples):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / "light-20261220.ndjson.gz", "ab") as fh:
        for t, boot, ws_pid, ws_start, sampler_start in samples:
            procs = [[1, 0, 0.0, 100, int(t - boot), "/sbin/launchd"],
                     [ws_pid, 1, 30.0, 5000, int(t - ws_start),
                      "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer -daemon"],
                     [900, 1, 0.5, 300, int(t - sampler_start), "/opt/python /Users/x/.local/bin/sysobs watch --interval 300"],
                     [901, 1, 222.0, 300, 50, "/usr/bin/heavy"]]
            rec = {"ts": m._iso_ms(t), "load": [3.0, 2.0, 1.0], "cores": 8, "duration_ms": 50, "status": "ok",
                   "boost": "", "note": "", "fields": list(m.LIGHT_FIELDS), "procs": procs}
            fh.write(gzip.compress((json.dumps(rec, separators=(",", ":")) + "\n").encode()))


class Backfill(Base):
    T0 = 1_797_730_000.0

    def run_backfill(self, samples, sleeps=()):
        light_file(self.m, Path(self.tmp.name) / "light", samples)
        return self.m.stalls_backfill(Path(self.tmp.name) / "light", "", sleeps=lambda: list(sleeps))

    def steady(self, n, start=None, boot=None, ws=410, sampler=None):
        start = self.T0 if start is None else start
        boot = self.T0 - 90000 if boot is None else boot
        return [(start + 300 * i, boot, ws, boot + 20, boot + 60 if sampler is None else sampler) for i in range(n)]

    def test_a_steady_cadence_is_nothing(self):
        self.assertEqual(self.run_backfill(self.steady(12)), [])

    def test_a_gap_with_a_new_boot_time_is_a_restart(self):
        a = self.steady(6)
        boot = a[-1][0] + 284.0                                  # booted 4m44s after the last sample
        b = self.steady(6, start=a[-1][0] + 889.0, boot=boot)
        out = self.run_backfill(a + b)
        self.assertEqual([r["class"] for r in out], ["restart"])
        self.assertEqual(round(out[0]["seconds"]), 889)
        self.assertIn("4m44s after the last sample", out[0]["detail"])
        self.assertEqual(out[0]["top"][0]["command"], "/usr/bin/heavy")

    def test_a_late_sample_with_no_sleep_and_no_restart_is_a_stall(self):
        a = self.steady(6)
        b = self.steady(6, start=a[-1][0] + 300 + 200.0)
        out = self.run_backfill(a + b)
        self.assertEqual([(r["class"], r["late_s"]) for r in out], [("stall", 200.0)])

    def test_a_late_sample_over_a_sleep_is_a_sleep(self):
        a = self.steady(6)
        b = self.steady(6, start=a[-1][0] + 300 + 3600.0)
        out = self.run_backfill(a + b, sleeps=[(a[-1][0] + 100, a[-1][0] + 3500)])
        self.assertEqual([r["class"] for r in out], ["sleep"])

    def test_a_restarted_sampler_is_detector_down(self):
        a = self.steady(6)
        start = a[-1][0] + 300 + 400.0
        b = self.steady(6, start=start, sampler=start - 3)
        self.assertEqual([r["class"] for r in self.run_backfill(a + b)], ["detector-down"])

    def test_a_replaced_window_server_is_a_ui_restart(self):
        a = self.steady(6)
        start = a[-1][0] + 61.0                                  # the off-schedule sample of 12-21
        boot = self.T0 - 90000
        b = [(start + 300 * i, boot, 44428, start - 53, start - 2) for i in range(6)]
        out = self.run_backfill(a + b)
        self.assertEqual([r["class"] for r in out], ["ui-restart"])
        self.assertEqual(out[0]["start"], self.m._iso_ms(start - 53))


class EndToEnd(Base):
    def test_a_stopped_procwatch_records_its_own_stall(self):
        """The real loop and the real clocks: this test's own child is stopped
        for three seconds with SIGSTOP and continued. Nothing else is touched."""
        env = {**os.environ, "SYSOBS_HOME": self.tmp.name, "SYSOBS_BOOST": "0"}
        p = subprocess.Popen([sys.executable, str(SRC), "procwatch", "--interval", "0.2", "--late", "1",
                              "--quiet"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            state = self.root / self.m.BEAT_STATE
            deadline = time.time() + 20
            while not state.exists() and time.time() < deadline:
                time.sleep(0.1)
            self.assertTrue(state.exists(), "the first beat was written")
            time.sleep(0.6)
            p.send_signal(signal.SIGSTOP)
            time.sleep(3.0)
            p.send_signal(signal.SIGCONT)
            deadline = time.time() + 20
            stalls = []
            while not stalls and time.time() < deadline:
                time.sleep(0.2)
                stalls = [r for r in self.log() if r["class"] == "stall"]
            p.send_signal(signal.SIGTERM)
            said = p.communicate(timeout=20)[1].decode()
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertEqual(len(stalls), 1, said)
        self.assertTrue(2.0 < stalls[0]["late_s"] < 15.0, stalls[0])
        self.assertTrue(stalls[0]["top"], "what was heaviest at recovery")
        self.assertEqual(p.returncode, 0, "SIGTERM is a clean stop")
        self.assertTrue(json.loads(state.read_text())["stopped"])
        self.assertTrue(self.m._ndjson_read(self.root / self.m.BEAT_LOG), "the distribution is written at the stop")


if __name__ == "__main__":
    unittest.main()
