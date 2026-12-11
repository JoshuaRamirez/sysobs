"""Another machine's light samples: gaps, the window summary, a pull that cannot connect.

No network beyond a TEST-NET address that never answers. python3 -m unittest tests.test_remote_light
"""
import gzip
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "bin" / "sysobs"


def load(home):
    os.environ["SYSOBS_HOME"] = home
    loader = importlib.machinery.SourceFileLoader("sysobs_remote_t", str(SRC))
    spec = importlib.util.spec_from_loader("sysobs_remote_t", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def rec(m, t, procs, interval=60.0, busy=10.0):
    return {"ts": m._iso_ms(t), "host": "vm", "load": [1.0, 1.0, 1.0], "cores": 8,
            "mem": {"total_kb": 1000, "available_kb": 400}, "cpu_busy_pct": busy, "interval_s": interval,
            "status": "ok", "fields": list(m.LIGHT_FIELDS), "procs": procs}


class RemoteLight(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = load(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gaps_between_before_and_after(self):
        m = self.m
        now = 1_800_000_000.0
        ts = [now - 3000, now - 2940, now - 2880, now - 600, now - 540]
        rows = [rec(m, t, []) for t in ts]
        gaps = m.light_gaps([r["ts"] for r in rows], (now - 3600, now), rows)
        self.assertEqual([g["why"].split(":")[0].split(" ")[0] for g in gaps], ["before", "the", "since"])
        self.assertEqual(gaps[1]["from"], rows[2]["ts"])
        self.assertEqual(gaps[1]["to"], rows[3]["ts"])
        self.assertEqual(gaps[1]["seconds"], 2280)

    def test_no_gap_inside_the_cadence(self):
        m = self.m
        now = 1_800_000_000.0
        rows = [rec(m, now - 3600 + 60 * i, []) for i in range(61)]
        self.assertEqual(m.light_gaps([r["ts"] for r in rows], (now - 3600, now), rows), [])

    def test_no_samples_is_one_gap(self):
        gaps = self.m.light_gaps([], (0.0, 3600.0), [])
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["seconds"], 3600)

    def test_summary_means_over_every_sample(self):
        m = self.m
        rows = [rec(m, 1000.0, [[1, 0, 100.0, 50, 9, "/usr/bin/dotnet test"], [2, 0, 1.0, 10, 9, "sshd"]]),
                rec(m, 1060.0, [[2, 0, 3.0, 12, 69, "sshd"]])]
        s = m.light_summary(rows, "cpu", 5)
        self.assertEqual(s["samples"], 2)
        top = {p["command"]: p for p in s["top"]}
        self.assertEqual(top["dotnet test"]["cpu_mean"], 50.0)     # absent from the second sample: counts 0
        self.assertEqual(top["dotnet test"]["cpu_peak"], 100.0)
        self.assertEqual(top["sshd"]["rss_peak_kb"], 12)
        self.assertEqual(s["top"][0]["command"], "dotnet test")
        self.assertEqual(s["busy_mean_pct"], 10.0)

    def test_read_from_another_machines_folder(self):
        m = self.m
        light = m.remote_dir("vm-x") / "light"
        light.mkdir(parents=True)
        t = time.time() - 30
        day = time.strftime("%Y%m%d", time.gmtime(t))
        with open(light / f"light-{day}.ndjson.gz", "wb") as fh:
            fh.write(gzip.compress((json.dumps(rec(m, t, [])) + "\n").encode()))
            fh.write(b"\x1f\x8b torn")                                  # a write cut short ends the read, not fails it
        self.assertEqual(len(m.light_read(m._iso_ms(t - 60), root=light)), 1)
        self.assertEqual(m.light_read(m._iso_ms(t - 60)), [])           # this Mac's own folder is untouched

    def test_unreachable_pull_is_recorded_not_raised(self):
        m = self.m
        d = m.remote_dir("nowhere")
        d.mkdir(parents=True)
        (d / "remote.json").write_text(json.dumps({"ssh": "dev@192.0.2.1", "path": "/x"}))
        r = m.remote_pull("nowhere", timeout=40)
        self.assertIn(r["outcome"], ("unreachable", "failed"))
        self.assertNotEqual(r["outcome"], "ok")
        self.assertEqual(m.remote_last_pull("nowhere")["ts"], r["ts"])
        self.assertIsNone(m.remote_last_ok("nowhere"))

    def test_bad_files_are_skipped_not_fatal(self):
        m = self.m
        light = m.remote_dir("vm-y") / "light"
        light.mkdir(parents=True)
        t = time.time() - 30
        day = time.strftime("%Y%m%d", time.gmtime(t))
        (light / f"light-{day}.ndjson.gz").write_bytes(
            gzip.compress(b"null\n5\n{\"ts\": 7}\n" + (json.dumps(rec(m, t, [])) + "\n").encode()))
        (light / "light-20000101.ndjson.gz").write_bytes(b"\x1f\x8b\x08\x00" + b"\xff" * 40)   # corrupt deflate
        self.assertEqual(len(m.light_read("", root=light)), 1)

    def test_bad_names_refused(self):
        for bad in ("", "../x", "Vm", "a/b"):
            with self.assertRaises(SystemExit):
                self.m.remote_dir(bad)


if __name__ == "__main__":
    unittest.main()
