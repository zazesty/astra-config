import json
import tempfile
import time
import unittest
from pathlib import Path

import vertex_spend_guard as g


class VertexSpendGuardTest(unittest.TestCase):
    def setUp(self):
        self.real_spend, self.real_ledger, self.real_poll = g.spend, g.LEDGER, g.POLL_SECONDS
        g.LEDGER = Path(tempfile.mkdtemp()) / "cap.json"
        g.LEDGER.write_text(json.dumps({"cap_usd": 10, "since": int(time.time())}))
        g.POLL_SECONDS = 0.2

    def tearDown(self):
        g.spend, g.LEDGER, g.POLL_SECONDS = self.real_spend, self.real_ledger, self.real_poll

    def test_refuses_launch_when_cap_spent(self):
        g.spend = lambda since, until=None, auth=None: (9.6, 0.0)
        self.assertEqual(g.run(["true"]), g.EXIT_CAP)

    def test_passes_child_exit_code_under_cap(self):
        g.spend = lambda since, until=None, auth=None: (1.0, 0.0)
        self.assertEqual(g.run(["bash", "-c", "exit 7"]), 7)

    def test_stops_child_when_spend_plus_lag_reaches_cap(self):
        calls = []

        def spend(since, until=None, auth=None):
            calls.append(1)
            return (1.0, 0.0) if len(calls) == 1 else (8.0, 1.6)
        g.spend = spend
        started = time.monotonic()
        self.assertEqual(g.run(["sleep", "60"]), g.EXIT_CAP)
        self.assertLess(time.monotonic() - started, 20)

    def test_fails_closed_when_monitoring_unavailable(self):
        calls = []

        def spend(since, until=None, auth=None):
            calls.append(1)
            if len(calls) == 1:
                return (0.0, 0.0)
            raise OSError("monitoring down")
        g.spend = spend
        self.assertEqual(g.run(["sleep", "60"]), g.EXIT_CAP)


if __name__ == "__main__":
    unittest.main()
