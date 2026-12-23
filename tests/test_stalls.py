"""Stall detection: the heartbeat's classes, the system's reports read as evidence, the backfill.

Stalls are simulated with injected clocks; two tests stop their own child process with SIGSTOP.
Nothing here loads or freezes the machine, and nothing reads the machine's own report folders:
every date, pid and report in the fixtures is invented. python3 -m unittest tests.test_stalls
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
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "bin" / "sysobs"


def load(home):
    os.environ["SYSOBS_HOME"] = home
    os.environ["SYSOBS_REPORT_DIRS"] = ""              # never the machine's own reports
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

    def beat(self, boot="BOOT-A", **kw):
        def sample(note):
            self.samples.append(note)
            return SAMPLE
        kw.setdefault("sample", sample)
        kw.setdefault("report_dirs", ())
        return self.m.Heartbeat(1.0, late=5.0, root=self.root, clocks=self.clock, boot=lambda: boot, **kw)

    def log(self):
        return self.m._ndjson_read(self.root / self.m.STALL_LOG)


class Classes(Base):
    def test_the_numbers(self):
        c = self.m.classify_beat
        self.assertEqual(c(1.0, 1.0, 1.0, 1.0, 5.0)[0], "")
        self.assertEqual(c(6.0, 6.0, 6.0, 1.0, 5.0)[0], "", "exactly 5 s late is inside the threshold")
        self.assertEqual(c(6.01, 6.01, 6.01, 1.0, 5.0)[0], "stall", "just over it is not")
        self.assertEqual(c(9.0, 9.0, 9.0, 1.0, 5.0), ("stall", {"late_s": 8.0}))
        self.assertEqual(c(121.0, 1.0, 1.0, 1.0, 5.0), ("clock-change", {"late_s": 0.0, "clock_step_s": 120.0}))
        self.assertEqual(c(-59.0, 1.0, 1.0, 1.0, 5.0)[0], "clock-change", "set back")
        cls, facts = c(309.0, 9.0, 9.0, 1.0, 5.0)
        self.assertEqual((cls, facts["clock_step_s"]), ("stall", 300.0), "a stall stays a stall when the clock also moved")

    def test_the_sleep_boundaries(self):
        c = self.m.classify_beat
        self.assertEqual(c(3601.0, 1.0, 3601.0, 1.0, 5.0), ("sleep", {"late_s": 0.0, "asleep_s": 3600.0}))
        self.assertEqual(c(2.0, 1.0, 2.0, 1.0, 5.0)[0], "sleep", "1 s on the continuous clock only is a sleep")
        self.assertEqual(c(1.99, 1.0, 1.99, 1.0, 5.0)[0], "", "0.99 s is not")
        # 8 s late by the awake clock and 0.99 s asleep: the lateness is awake lateness, so a stall
        self.assertEqual(c(9.99, 9.0, 9.99, 1.0, 5.0)[0], "stall")
        # asleep an hour and exactly at the threshold awake: a sleep only
        cls, facts = c(3606.0, 6.0, 3606.0, 1.0, 5.0)
        self.assertEqual((cls, "also_stall" in facts), ("sleep", False))
        # asleep an hour, then 20 s awake before the beat: both
        cls, facts = c(3621.0, 21.0, 3621.0, 1.0, 5.0)
        self.assertEqual((cls, facts["also_stall"], facts["late_s"], facts["asleep_s"]), ("sleep", True, 20.0, 3600.0))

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
        self.assertEqual(hb.beat()["class"], "stall")
        hb.settle()
        (rec,) = self.log()
        self.assertEqual(rec["class"], "stall")
        self.assertEqual(rec["late_s"], 42.0)
        self.assertEqual(rec["seconds"], 42.0)
        self.assertEqual(rec["start"], self.m._iso_ms(end_due))
        self.assertEqual(rec["load"], [9.5, 4.0, 2.0])
        self.assertEqual(rec["top"][0]["command"], "/usr/bin/heavy --x")
        self.assertEqual(len(self.samples), 1, "one ps, at recovery")
        self.clock.tick(1.0)
        self.assertIsNone(hb.beat(), "the beat after recovery is an ordinary one")

    def test_a_sleep_is_not_a_stall(self):
        hb = self.beat()
        hb.start()
        self.clock.tick(1.0, asleep=7200.0)
        rec = hb.beat()
        hb.settle()
        self.assertEqual(rec["class"], "sleep")
        self.assertEqual(rec["asleep_s"], 7200.0)
        self.assertEqual(self.samples, [])
        self.assertEqual([r["class"] for r in self.log()], ["sleep"])

    def test_asleep_and_then_late_while_awake_is_a_sleep_and_a_stall(self):
        hb = self.beat()
        hb.start()
        self.clock.tick(21.0, asleep=3600.0)                    # an hour asleep, 20 s late by the awake clock
        hb.beat()
        hb.settle()
        log = self.log()
        self.assertEqual([r["class"] for r in log], ["sleep", "stall"])
        self.assertEqual((log[1]["late_s"], log[1]["asleep_s"], log[1]["seconds"]), (20.0, 3600.0, 20.0))
        self.assertIn("beside a sleep", log[1]["detail"])
        self.assertEqual(len(self.samples), 1, "the stall has its recovery sample")
        listed = [r["class"] for r in self.m.stalls_collect(0.0, root=self.root, report_dirs=())]
        self.assertIn("stall", listed, "and it is a row of its own, listed by default")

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
        self.clock.t = [self.clock.t[0] + 900.0, 40.0, 40.0]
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
            hb.settle()
        self.assertEqual(len(self.samples), 1)
        self.assertEqual(len(self.log()), 4)
        self.assertIn("sample_skipped", self.log()[-1])
        self.clock.tick(70.0)
        hb.beat()
        hb.settle()
        self.assertEqual(len(self.samples), 2)

    def test_a_failing_recovery_sample_still_leaves_the_record(self):
        def boom(note):
            raise OSError("ps gone")
        hb = self.beat(sample=boom)
        hb.start()
        self.clock.tick(20.0)
        hb.beat()
        hb.settle()
        (rec,) = self.log()
        self.assertEqual(rec["class"], "stall")
        self.assertIn("ps gone", rec["sample_error"])

    def test_a_ps_that_timed_out_leaves_the_record_without_the_list(self):
        hb = self.beat(sample=lambda note: {"status": "ps failed (rc 124)", "procs": [], "load": [1, 1, 1]})
        hb.start()
        self.clock.tick(20.0)
        hb.beat()
        hb.settle()
        (rec,) = self.log()
        self.assertEqual((rec["class"], rec["sample_error"]), ("stall", "ps failed (rc 124)"))
        self.assertNotIn("top", rec)

    def test_guard_swallows_a_heartbeat_failure(self):
        hb = self.beat()

        def boom():
            raise RuntimeError("x")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(hb.guard(boom))
            self.assertIsNone(hb.guard(boom))
        self.assertTrue(hb.failed)
        self.assertEqual(err.getvalue().count("heartbeat"), 1, "said once")


class OffTheLoop(Base):
    """Nothing slow runs on procwatch's loop: the recovery ps and the report
    scan are threads, and a beat that falls due while one works is measured."""

    def test_a_slow_recovery_sample_does_not_hold_the_beat_or_the_stop(self):
        release, entered = threading.Event(), threading.Event()

        def slow(note):
            entered.set()
            release.wait(30)
            return SAMPLE
        hb = self.beat(sample=slow)
        hb.start()
        self.clock.tick(20.0)
        t0 = time.perf_counter()
        self.assertEqual(hb.beat()["class"], "stall")
        self.assertTrue(entered.wait(5))
        for _ in range(3):                                      # the loop goes on beating meanwhile
            self.clock.tick(1.0)
            self.assertIsNone(hb.beat())
        self.assertEqual(self.log(), [], "the record waits for the sample")
        hb.stop()                                               # SIGTERM arrives: no waiting for ps
        self.assertLess(time.perf_counter() - t0, 2.0)
        (rec,) = self.log()
        self.assertEqual(rec["class"], "stall")
        self.assertIn("stopped before the recovery sample", rec["sample_error"])
        self.assertTrue(json.loads((self.root / self.m.BEAT_STATE).read_text())["stopped"])
        release.set()
        hb.settle()
        self.assertEqual(len(self.log()), 1, "the late sample does not write the stall a second time")

    def test_a_sample_that_never_returns_is_given_up_on_a_later_beat(self):
        release = threading.Event()
        hb = self.beat(sample=lambda note: release.wait(30) and SAMPLE)
        hb.start()
        self.clock.tick(20.0)
        hb.beat()
        for _ in range(int(self.m.STALL_SAMPLE_TIMEOUT) + 2):
            self.clock.tick(1.0)
            hb.beat()
        self.assertEqual(self.log(), [])
        self.clock.tick(1.0)
        hb.beat()
        (rec,) = self.log()
        self.assertIn("did not return", rec["sample_error"])
        release.set()
        hb.settle()
        self.assertEqual(len(self.log()), 1)

    def test_a_stall_that_overlaps_a_report_scan_is_recorded(self):
        release, entered = threading.Event(), threading.Event()
        hb = self.beat()

        def slow_scan():
            entered.set()
            release.wait(30)
            return []
        hb.reports = slow_scan
        hb.start()                                              # the first scan starts here, in its thread
        self.assertTrue(entered.wait(5))
        self.clock.tick(9.0)                                    # the loop was held 8 s while the scan ran
        self.assertEqual(hb.beat()["class"], "stall")
        release.set()
        hb.settle()
        self.assertEqual([(r["class"], r["late_s"]) for r in self.log()], [("stall", 8.0)])

    def test_a_scan_does_not_excuse_the_next_beat(self):
        hb = self.beat()
        hb.start()
        hb.settle()
        self.clock.tick(self.m.STALL_REPORTS_EVERY + 1.0 - self.clock.t[1] + 5000.0)
        hb.beat()                                               # this beat starts the periodic scan
        hb.settle()
        self.clock.tick(10.0)
        self.assertEqual(hb.beat()["class"], "stall", "the beat after a scan is measured from the beat before it")
        hb.settle()


class Recovery(Base):
    def test_a_beat_file_that_is_not_numbers_is_treated_as_absent_and_rewritten(self):
        self.root.mkdir(parents=True)
        for bad in ('{"wall":"yesterday","boot":"X"}', '{"wall":null}', "[1,2]", "not json", '"wall"'):
            (self.root / self.m.BEAT_STATE).write_text(bad)
            hb = self.beat()
            self.assertIsNone(hb.start(), bad)
            self.assertIsNotNone(hb.last, bad)
            self.assertIsInstance(json.loads((self.root / self.m.BEAT_STATE).read_text())["wall"], float)
        self.assertEqual(self.log(), [])

    def test_an_unwritable_folder_is_retried_once_a_minute_and_recovers(self):
        blocker = Path(self.tmp.name) / "stalls"
        blocker.write_text("a file where the folder should be")
        starts = []
        hb = self.m.Heartbeat(1.0, late=5.0, root=self.root, clocks=self.clock,
                              boot=lambda: starts.append(1) or "B", sample=lambda n: SAMPLE, report_dirs=())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            hb.guard(hb.start)
            for _ in range(50):
                self.clock.tick(1.0)
                hb.guard(hb.beat)
            self.assertEqual(len(starts), 1, "no retry inside the minute")
            for _ in range(15):
                self.clock.tick(1.0)
                hb.guard(hb.beat)
            self.assertEqual(len(starts), 2, "one retry after it")
            blocker.unlink()
            for _ in range(61):
                self.clock.tick(1.0)
                hb.guard(hb.beat)
        self.assertEqual(err.getvalue().count("heartbeat"), 1, "said once")
        self.assertIsNotNone(hb.last, "the heartbeat started once the folder could be written")
        self.clock.tick(30.0)
        self.assertEqual(hb.beat()["class"], "stall")
        hb.settle()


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
        hb.settle()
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


class FailedWrites(Base):
    """A record that cannot be written must not bend what comes after it."""

    def block_log(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / self.m.STALL_LOG).mkdir()                  # an append to a folder fails

    def unblock_log(self):
        (self.root / self.m.STALL_LOG).rmdir()

    def test_a_record_that_could_not_be_written_does_not_make_later_beats_late(self):
        hb = self.beat()
        hb.start()
        self.block_log()
        with contextlib.redirect_stderr(io.StringIO()):
            self.clock.tick(1.0, asleep=600.0)
            self.assertIsNone(hb.guard(hb.beat), "the sleep record could not be written")
            for _ in range(31):                                 # 31 beats, each on time
                self.clock.tick(1.0)
                hb.guard(hb.beat)
        self.unblock_log()
        for _ in range(3):
            self.clock.tick(1.0)
            self.assertIsNone(hb.beat())
        hb.settle()
        self.assertEqual(self.log(), [], "no stall and no second sleep: the beats were on time")
        self.assertEqual(self.samples, [])

    def test_a_restart_whose_record_could_not_be_written_is_not_lost(self):
        m = self.m
        hb = self.beat(boot="BOOT-A")
        hb.start()
        self.clock.tick(1.0)
        hb.beat()
        before = json.loads((self.root / m.BEAT_STATE).read_text())
        self.block_log()
        self.clock.t = [self.clock.t[0] + 900.0, 40.0, 40.0]    # the Mac restarted
        hb2 = self.beat(boot="BOOT-B")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(hb2.guard(hb2.start))
            self.assertEqual(json.loads((self.root / m.BEAT_STATE).read_text()), before,
                             "the last beat of the boot before stays until the restart is on record")
            self.clock.tick(30.0)
            hb2.guard(hb2.beat)
        self.unblock_log()
        self.clock.tick(m.BEAT_RETRY_EVERY)
        rec = hb2.beat()                                        # the retry, a minute after the failed start
        self.assertEqual((rec["class"], rec["clean_stop"]), ("restart", False))
        self.assertEqual(rec["start"], m._iso_ms(before["wall"]))
        self.assertEqual([r["class"] for r in self.log()], ["restart"])
        self.assertEqual(json.loads((self.root / m.BEAT_STATE).read_text())["boot"], "BOOT-B")
        # and a third run does not record it again
        self.clock.tick(1.0)
        self.assertIsNone(self.beat(boot="BOOT-B").start())

    def test_two_threads_at_the_rotation_point_keep_the_rotated_file(self):
        m = self.m
        path = self.root / m.STALL_LOG
        self.root.mkdir(parents=True)
        real_replace = os.replace

        def slow_replace(a, b):                                 # widen the window between the size check and the move
            time.sleep(0.05)
            real_replace(a, b)
        big = "x" * (m.STALL_ROTATE_BYTES + 1) + "\n"
        with mock.patch.object(m.os, "replace", slow_replace):
            for trial in range(4):
                path.write_text(big)
                go = threading.Barrier(2)

                def append(i):
                    go.wait(5)
                    m._stall_append(path, {"class": "stall", "n": i})
                threads = [threading.Thread(target=append, args=(i,)) for i in range(2)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(10)
                self.assertEqual(path.with_name(path.name + ".1").stat().st_size, len(big),
                                 f"trial {trial}: the rotated file was overwritten")
                self.assertEqual(len(path.read_text().splitlines()), 2, "both records are in the new file")

    def test_a_line_whose_report_is_not_text_does_not_stop_the_reading(self):
        m = self.m
        self.root.mkdir(parents=True)
        good = ('{"class":"stall","start":"2030-01-02T00:00:00.000Z","end":"2030-01-02T00:00:09.000Z",'
                '"source":"heartbeat","seconds":9}\n')
        odd = ('{"class":"watchdog","start":"2030-01-02T01:00:00.000Z","end":"2030-01-02T01:00:40.000Z",'
               '"source":"report","seconds":40,"report":%s,"process":%s}\n')
        (self.root / m.STALL_LOG).write_text(odd % ('["a","b"]', '"logd"') + odd % ('{"x":1}', '["logd"]')
                                             + odd % ("7", '{"p":1}') + good)
        hb = self.beat()
        self.assertIsNone(hb.start())
        self.assertIsNotNone(hb.last, "the heartbeat started")
        self.assertEqual(hb.seen_reports, set())
        recs = m.stalls_collect(0.0, root=self.root, report_dirs=())
        self.assertEqual([r["class"] for r in recs if r["source"] == "heartbeat"], ["stall"])
        for r in recs:
            self.assertNotIsInstance(r.get("report"), (list, dict, int))
            self.assertNotIsInstance(r.get("process"), (list, dict))
        for argv in (["stalls", "--since", "36500d", "--json"], ["stalls", "--since", "36500d"]):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(m.main(argv), 0)


IPS_WS = ('{"app_name":"WindowServer","timestamp":"2030-01-02 03:05:10.00 -0700","bug_type":"309","name":"WindowServer"}\n'
          + json.dumps({"captureTime": "2030-01-02 03:04:05.2500 -0700", "procName": "WindowServer", "pid": 300,
                        "termination": {"namespace": "WATCHDOG", "details": [
                            "checkin with service: WindowServer (0 induced crashes) returned not alive with context:",
                            "unresponsive dispatch queue(s): com.apple.WindowServer.HIDEvents(tid:1) "
                            "unresponsive work processor(s): WindowServer main thread",
                            "40 seconds since last successful checkin, 1000 total successful checkins since 10000 seconds ago"]}},
                       indent=2))
IPS_CRASH = ('{"app_name":"zsh","timestamp":"2030-01-01 10:00:00.00 -0700","bug_type":"309"}\n'
             + json.dumps({"captureTime": "2030-01-01 10:00:00.0000 -0700", "procName": "zsh",
                           "termination": {"namespace": "SIGNAL"}}))
IPS_LOGD = ('{"app_name":"logd","timestamp":"2030-01-02 03:02:20.00 -0700","bug_type":"309"}\n'
            + json.dumps({"captureTime": "2030-01-02 03:02:15.0000 -0700", "procName": "logd",
                          "termination": {"namespace": "WATCHDOG", "details": [
                              "returned not alive with context: unresponsive dispatch queue(s): q(tid:2)",
                              "40 seconds since last successful checkin, 900 total successful checkins"]}}))
# shapes that are not the expected one: each must be passed over, none may raise
IPS_LIST = '{"app_name":"a","bug_type":"309"}\n["WATCHDOG", {"termination": {"namespace": "WATCHDOG"}}]'
IPS_TERM_STRING = '{"app_name":"b","bug_type":"309"}\n{"procName": "b", "termination": "WATCHDOG"}'
IPS_DETAILS_STRING = ('{"app_name":"c","bug_type":"309"}\n{"procName": "c", "captureTime": 5, '
                      '"termination": {"namespace": "WATCHDOG", "details": "one string"}}')
SPIN = '''Date/Time:        2030-01-02 03:02:05.000 -0700
End time:         2030-01-02 03:02:10.500 -0700
OS Version:       macOS 99.0 (Build 00A000)
Reason:           (1 monitored services unresponsive): checkin with service: logd (0 induced crashes) returned not alive with context: unresponsive dispatch queue(s): q(tid:2)  40 seconds since last successful checkin, 900 total successful checkins

Command:          logd
Path:             /usr/libexec/logd

Event:            service process watchdog
Duration:         5.50s
'''
HANG = '''Date/Time:        2030-01-03 11:00:00.000 -0700
End time:         2030-01-03 11:09:45.000 -0700
OS Version:       macOS 99.0 (Build 00A000)

Command:          Terminal
Path:             /Applications/Terminal.app/Contents/MacOS/Terminal

Event:            hang
Duration:         585.00s
'''
PANIC = ('{"bug_type":"210","timestamp":"2030-01-01 19:00:30.00 -0700","os_version":"macOS 99.0 (00A000)"}\n'
         '{\n  "product" : "Mac0,0",\n  "panicString" : "panic(cpu 0 caller 0xfffffe0000000000): userspace watchdog timeout: '
         'no successful checkins from WindowServer (2 induced crashes) in 120 seconds\\nservice returned not alive"\n}\n')
RESET = ('{"bug_type":"115","timestamp":"2030-01-01 19:00:38.00 -0700","name":"Reset count"}\n'
         "Date: 2030-01-01 19:00:38.19 -0700\nReset count: 1\nBoot faults: wdog,reset_in_1 timeout\n")


class Reports(Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name) / "DiagnosticReports"
        self.dir.mkdir()
        for name, text in (("WindowServer-2030-01-02-030510.000.ips", IPS_WS),
                           ("zsh-2030-01-01-100000.ips", IPS_CRASH),
                           ("logd_2030-01-02-030230_Some-Host.userspace_watchdog_timeout.spin", SPIN),
                           ("Terminal_2030-01-03-110950_Some-Host.hang", HANG),
                           ("panic-full-2030-01-01-190030.0002.panic", PANIC),
                           ("ResetCounter-2030-01-01-190038.diag", RESET),
                           ("Game_2030-01-02-020000_Some-Host.cpu_resource.diag", "Date/Time: 2030-01-02 02:00:00.000 -0700\n"),
                           ("broken.ips", '{"x":1}\n{"termination": "WATCHDOG" not json'),
                           ("list-2030-01-01-000001.ips", IPS_LIST),
                           ("termstring-2030-01-01-000002.ips", IPS_TERM_STRING),
                           ("detailstring-2030-01-01-000003.ips", IPS_DETAILS_STRING)):
            (self.dir / name).write_text(text)

    def hb(self):
        return self.beat(boot="B", report_dirs=(self.dir,))

    def test_each_report_kind(self):
        m = self.m
        by = {r["report"].split("_")[0].split("-")[0]: r for r in m.reports_scan([self.dir])}
        self.assertEqual(sorted(by), ["ResetCounter", "Terminal", "WindowServer", "logd", "panic"],
                         "an ordinary crash, a cpu report and reports of another shape are not evidence")
        ws = by["WindowServer"]
        self.assertEqual((ws["class"], ws["seconds"], ws["process"]), ("ui-freeze", 40.0, "WindowServer"))
        self.assertEqual(ws["end"], "2030-01-02T10:04:05.250Z")
        self.assertEqual(ws["start"], "2030-01-02T10:03:25.250Z")
        self.assertIn("WindowServer main thread 40 seconds since last successful checkin", ws["detail"])
        self.assertNotIn("total successful", ws["detail"])
        self.assertEqual((by["logd"]["class"], by["logd"]["start"]), ("watchdog", "2030-01-02T10:01:25.000Z"))
        self.assertEqual((by["Terminal"]["class"], round(by["Terminal"]["seconds"])), ("app-hang", 585))
        self.assertEqual(by["panic"]["class"], "panic")
        self.assertIn("userspace watchdog timeout: no successful checkins from WindowServer", by["panic"]["detail"])
        self.assertNotIn("caller 0x", by["panic"]["detail"])
        self.assertEqual(by["ResetCounter"]["class"], "reset")
        self.assertIn("wdog", by["ResetCounter"]["detail"])

    def test_a_report_of_another_shape_is_passed_over_not_raised(self):
        m = self.m
        for name in ("list-2030-01-01-000001.ips", "termstring-2030-01-01-000002.ips", "broken.ips"):
            self.assertIsNone(m.report_evidence(self.dir / name), name)
        odd = m.report_evidence(self.dir / "detailstring-2030-01-01-000003.ips")
        self.assertIsNone(odd, "a capture time that is not text gives no record")
        with mock.patch.object(m, "_report_evidence", side_effect=AttributeError("x")):
            self.assertEqual(m.reports_scan([self.dir]), [], "whatever one report raises, the folder is read on")
        self.assertIsNone(m.report_evidence(self.dir / "no such file.ips"))

    def test_the_command_survives_odd_reports_and_odd_log_lines(self):
        m = self.m
        m.REPORT_DIRS = (self.dir,)
        self.root.mkdir(parents=True)
        (self.root / m.STALL_LOG).write_text('{"class":"stall"}\n[1]\n{"class":5,"start":"x","end":"y","source":1}\n'
                                             '{"class":"stall","start":"2030-01-02T00:00:00.000Z",'
                                             '"end":"2030-01-02T00:00:09.000Z","source":"heartbeat","seconds":9}\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = m.main(["stalls", "--since", "36500d", "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out.getvalue())
        self.assertEqual(len([r for r in doc["stalls"] if r["class"] == "stall"]), 1)
        self.assertEqual(len([r for r in doc["stalls"] if r["source"] == "report"]), 5)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.main(["stalls", "--since", "36500d"]), 0)

    def test_the_host_name_is_left_out_of_the_report_field(self):
        m = self.m
        self.assertEqual(m._report_name("App_2030-01-02-030405_Some-Host.hang"), "App_2030-01-02-030405.hang")
        self.assertEqual(m._report_name("App Name_2030-01-02-030405_host.with.dots.cpu_resource.diag"),
                         "App Name_2030-01-02-030405.cpu_resource.diag")
        self.assertEqual(m._report_name("WindowServer-2030-01-02-030510.000.ips"),
                         "WindowServer-2030-01-02-030510.000.ips", "a name without a host is kept")
        hb = self.hb()
        hb.start()
        hb.settle()
        text = (self.root / m.STALL_LOG).read_text()
        self.assertNotIn("Some-Host", text)
        self.assertIn('"report":"logd_2030-01-02-030230.userspace_watchdog_timeout.spin"', text)
        out = io.StringIO()
        m.REPORT_DIRS = (self.dir,)
        with contextlib.redirect_stdout(out):
            m.main(["stalls", "--since", "36500d", "--json"])
        self.assertNotIn("Some-Host", out.getvalue())

    def test_the_heartbeat_logs_each_report_once(self):
        hb = self.hb()
        hb.start()
        hb.settle()
        self.assertEqual(len(self.log()), 5)
        self.assertEqual(hb.reports(), [], "the folder did not change")
        (self.dir / "Browser_2030-01-04-010101_Some-Host.hang").write_text(HANG)
        os.utime(self.dir, (time.time() + 5, time.time() + 5))
        self.assertEqual([r["class"] for r in hb.reports()], ["app-hang"])
        # a new run reads what is already logged and adds nothing
        hb2 = self.hb()
        hb2.start()
        hb2.settle()
        self.assertEqual(len(self.log()), 6)

    def test_two_reports_of_one_event_are_one_row(self):
        m = self.m
        (self.dir / "logd-2030-01-02-030220.ips").write_text(IPS_LOGD)      # the same event, 10 s after the spin
        (self.dir / "logd_2030-01-02-040000_Some-Host.userspace_watchdog_timeout.spin").write_text(
            SPIN.replace("03:02:", "04:00:"))                               # another event an hour later
        recs = [r for r in m.stalls_collect(0.0, root=self.root, report_dirs=[self.dir]) if r.get("process") == "logd"]
        self.assertEqual(len(recs), 2)
        one = recs[0]
        self.assertEqual(one["reports"], ["logd_2030-01-02-030230.userspace_watchdog_timeout.spin",
                                          "logd-2030-01-02-030220.ips"])
        self.assertEqual((one["start"], one["end"]), ("2030-01-02T10:01:25.000Z", "2030-01-02T10:02:15.000Z"))
        self.assertIn("ended it", one["detail"])
        self.assertNotIn("reports", recs[1])

    def test_the_window_server_starting_again_is_recorded(self):
        hb = self.beat()
        hb.start()
        ev = [{"ts": "2030-01-02T10:04:04.000Z", "event": "start", "pid": 4000,
               "exe": "/System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/Resources/WindowServer"},
              {"ts": "2030-01-02T10:04:04.000Z", "event": "exit", "pid": 300, "exe": "/x/WindowServer"},
              {"ts": "2030-01-02T10:04:05.000Z", "event": "start", "pid": 5, "exe": "/bin/ls"}]
        out = hb.note_events(ev)
        self.assertEqual([(r["class"], r["source"], r["pid"]) for r in out], [("ui-restart", "procwatch", 4000)])

    def test_the_command_lists_them_with_the_evidence_joined(self):
        m = self.m
        m.REPORT_DIRS = (self.dir,)
        hb = self.beat(boot="BOOT-A")
        self.clock.t[0] = m._epoch("2030-01-02T01:50:00.000Z")
        hb.start()
        self.clock.t = [m._epoch("2030-01-02T02:05:00.000Z"), 30.0, 30.0]
        self.beat(boot="BOOT-B").start()
        recs = m.stalls_collect(m._epoch("2029-12-25T00:00:00.000Z"))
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
    T0 = 1_900_000_000.0

    def run_backfill(self, samples, sleeps=(), log_from=0.0):
        light_file(self.m, Path(self.tmp.name) / "light", samples)
        self.asked = []
        return self.m.stalls_backfill(
            Path(self.tmp.name) / "light", "",
            power=lambda: self.asked.append(1) or {"from": log_from, "sleeps": list(sleeps)})

    def steady(self, n, start=None, boot=None, ws=300, sampler=None):
        start = self.T0 if start is None else start
        boot = self.T0 - 90000 if boot is None else boot
        return [(start + 300 * i, boot, ws, boot + 20, boot + 60 if sampler is None else sampler) for i in range(n)]

    def test_a_steady_cadence_is_nothing(self):
        self.assertEqual(self.run_backfill(self.steady(12)), [])
        self.assertEqual(self.asked, [], "the power log is not read when no gap needs it")

    def test_a_gap_from_before_the_power_log_begins_is_unknown_not_a_stall(self):
        a = self.steady(6)
        b = self.steady(6, start=a[-1][0] + 300 + 200.0)
        out = self.run_backfill(a + b, log_from=a[-1][0] + 60.0)     # the log begins inside the gap
        self.assertEqual([(r["class"], r["late_s"]) for r in out], [("unknown", 200.0)])
        self.assertIn("the power log begins at", out[0]["detail"])
        self.assertIn("a sleep cannot be ruled out", out[0]["detail"])

    def test_a_power_log_that_cannot_be_read_is_unknown_too(self):
        a = self.steady(6)
        b = self.steady(6, start=a[-1][0] + 300 + 200.0)
        out = self.run_backfill(a + b, log_from=None)
        self.assertEqual([r["class"] for r in out], ["unknown"])
        self.assertIn("could not be read", out[0]["detail"])

    def test_a_gap_the_power_log_covers_from_its_first_second_is_a_stall(self):
        a = self.steady(6)
        b = self.steady(6, start=a[-1][0] + 300 + 200.0)
        self.assertEqual([r["class"] for r in self.run_backfill(a + b, log_from=a[-1][0])], ["stall"])

    def test_the_power_log_is_parsed_with_where_it_begins(self):
        m = self.m
        text = ("PM ASL data store: /var/log/powermanagement\n"
                "2030-01-02 01:00:00 -0700 Assertions          \tPID 1(x) Created\n"
                "2030-01-02 02:00:00 -0700 Sleep               \tEntering Sleep state\n"
                "2030-01-02 02:00:01 -0700 Wake Requests       \t[process=x]\n"
                "2030-01-02 02:30:00 -0700 DarkWake            \tDarkWake from Deep Idle\n"
                "2030-01-02 03:00:00 -0700 Sleep               \tEntering Sleep state\n"
                "2030-01-02 03:10:00 -0700 Wake                \tWake from Deep Idle\n")
        with mock.patch.object(m, "_run", return_value=(0, text)):
            log = m.power_log()
        self.assertEqual(log["from"], m._epoch("2030-01-02T08:00:00.000Z"))
        self.assertEqual([round(w - s) for s, w in log["sleeps"]], [1800, 600])
        with mock.patch.object(m, "_run", return_value=(1, "")):
            self.assertEqual(m.power_log(), {"from": None, "sleeps": []})

    def test_a_gap_with_a_new_boot_time_is_a_restart(self):
        a = self.steady(6)
        boot = a[-1][0] + 200.0                                  # booted 3m20s after the last sample
        b = self.steady(6, start=a[-1][0] + 800.0, boot=boot)
        out = self.run_backfill(a + b)
        self.assertEqual([r["class"] for r in out], ["restart"])
        self.assertEqual(round(out[0]["seconds"]), 800)
        self.assertIn("3m20s after the last sample", out[0]["detail"])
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
        start = a[-1][0] + 70.0                                  # an off-schedule sample: the sampler came back
        boot = self.T0 - 90000
        b = [(start + 300 * i, boot, 4000, start - 50, start - 2) for i in range(6)]
        out = self.run_backfill(a + b)
        self.assertEqual([r["class"] for r in out], ["ui-restart"])
        self.assertEqual(out[0]["start"], self.m._iso_ms(start - 50))


class EndToEnd(Base):
    """The real loop and the real clocks, on this test's own child process.
    The child reads no report folder but an empty temporary one."""

    def spawn(self, *extra, path=None):
        empty = Path(self.tmp.name) / "no-reports"
        empty.mkdir(exist_ok=True)
        env = {**os.environ, "SYSOBS_HOME": self.tmp.name, "SYSOBS_BOOST": "0", "SYSOBS_REPORT_DIRS": str(empty)}
        if path:
            env["PATH"] = path
        p = subprocess.Popen([sys.executable, str(SRC), "procwatch", "--interval", "0.2", "--late", "1",
                              "--quiet", *extra], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        state = self.root / self.m.BEAT_STATE
        deadline = time.time() + 20
        while not state.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(state.exists(), "the first beat was written")
        time.sleep(0.8)                                         # a few ordinary beats first
        return p, state

    def stop_and_continue(self, p, seconds):
        p.send_signal(signal.SIGSTOP)
        time.sleep(seconds)
        p.send_signal(signal.SIGCONT)

    def test_a_stopped_procwatch_records_its_own_stall(self):
        p, state = self.spawn()
        try:
            self.stop_and_continue(p, 3.0)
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
        self.assertEqual([r for r in self.log() if r["source"] == "report"], [], "no report of this machine was read")

    def test_sigterm_does_not_wait_for_a_recovery_ps_that_hangs(self):
        """A `ps` that never answers (a stand-in first on PATH) must neither
        hold the loop nor delay the exit; the stall is still recorded."""
        fake = Path(self.tmp.name) / "fakebin"
        fake.mkdir()
        (fake / "ps").write_text("#!/bin/sh\nexec /bin/sleep 60\n")
        (fake / "ps").chmod(0o755)
        p, state = self.spawn(path=f"{fake}:/usr/bin:/bin:/usr/sbin:/sbin")
        try:
            self.stop_and_continue(p, 2.5)
            time.sleep(1.0)                                     # the late beat has been seen; ps is hanging
            self.assertEqual([r for r in self.log() if r["class"] == "stall"], [], "the record waits for ps")
            t0 = time.time()
            p.send_signal(signal.SIGTERM)
            said = p.communicate(timeout=20)[1].decode()
            took = time.time() - t0
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
            subprocess.run(["/usr/bin/pkill", "-f", f"{fake}/ps"], capture_output=True)
        self.assertLess(took, 3.0, f"exit took {took:.1f}s; {said}")
        self.assertEqual(p.returncode, 0)
        stalls = [r for r in self.log() if r["class"] == "stall"]
        self.assertEqual(len(stalls), 1, said)
        self.assertIn("stopped before the recovery sample", stalls[0]["sample_error"])
        self.assertTrue(json.loads(state.read_text())["stopped"])


if __name__ == "__main__":
    unittest.main()
