import os
import sys
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import desk_boot
import morning_watch
from morning_watch import reset_for_tests
from morning_watch import start_if_railway


@contextmanager
def railway_env(**updates):
    managed = {"PORT", "RAILWAY_ENVIRONMENT"}
    with patch.dict(os.environ, updates, clear=False):
        for key in managed:
            if key not in updates:
                os.environ.pop(key, None)
        yield


class MorningWatchTests(unittest.TestCase):
    def setUp(self):
        reset_for_tests()

    def tearDown(self):
        reset_for_tests()

    def test_local_runs_leave_the_watch_idle(self):
        with railway_env(), patch.object(morning_watch.threading, "Thread") as thread:
            self.assertFalse(start_if_railway())
        thread.assert_not_called()

    def test_railway_starts_one_daemon_thread(self):
        with railway_env(RAILWAY_ENVIRONMENT="production"), patch.object(
            morning_watch.threading, "Thread"
        ) as thread:
            self.assertTrue(start_if_railway())
            self.assertFalse(start_if_railway())
        self.assertEqual(thread.call_count, 1)
        self.assertEqual(thread.call_args.kwargs.get("name"), "morning-watch")
        self.assertTrue(thread.call_args.kwargs.get("daemon"))
        thread.return_value.start.assert_called_once()

    def test_process_start_arms_the_watch_before_streamlit(self):
        order = []
        saved_argv = list(sys.argv)

        def serve():
            order.append("serve")

        try:
            with (
                railway_env(RAILWAY_ENVIRONMENT="production", PORT="9099"),
                patch.object(morning_watch.threading, "Thread") as thread,
                patch("telegram_inbox.start_if_configured", return_value=False),
                patch.object(desk_boot, "streamlit_main", serve),
            ):
                thread.return_value.start.side_effect = lambda: order.append("watch")
                desk_boot.main()
        finally:
            sys.argv = saved_argv
        self.assertEqual(order, ["watch", "serve"])
        self.assertEqual(thread.call_args.kwargs.get("name"), "morning-watch")
        thread.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
