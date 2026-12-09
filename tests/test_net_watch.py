"""net-watch's behaviour fixtures, run under unittest discover.

No network: probes are stubbed. python3 -m unittest tests.test_net_watch
"""
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "bin" / "net-watch"


class NetWatchSelftest(unittest.TestCase):
    def test_selftest_passes(self):
        loader = importlib.machinery.SourceFileLoader("net_watch", str(SRC))
        spec = importlib.util.spec_from_loader("net_watch", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        self.assertEqual(mod.selftest(), 0)


if __name__ == "__main__":
    unittest.main()
