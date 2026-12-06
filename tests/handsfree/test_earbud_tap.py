"""Earbuds taken off or put in their case send a tap's pause key and disconnect seconds later: that is not a tap."""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from tests import sandbox  # first: a throwaway HOME
import callprobe
import turn
from routing import Heard

assert sandbox.HOME

LOUD = (np.sin(np.arange(480) / 3) * 8000).astype(np.int16)  # a steady voice: no pause ends the turn
STAY = 0.4  # BUDS_STAY_S for these tests, seconds


class BudsLeft(unittest.TestCase):
    def test_a_disconnect_after_the_key_counts_however_late(self):
        self.assertTrue(turn.buds_left(gone_at=106.0, tapped_at=100.0))  # the longest gap in the log

    def test_a_disconnect_just_before_the_key_counts(self):
        self.assertTrue(turn.buds_left(gone_at=99.5, tapped_at=100.0))

    def test_an_earlier_disconnect_does_not(self):
        self.assertFalse(turn.buds_left(gone_at=95.0, tapped_at=100.0))

    def test_buds_that_never_disconnected_did_not_leave(self):
        self.assertFalse(turn.buds_left(gone_at=0.0, tapped_at=100.0))

    def test_the_hold_outlasts_every_gap_measured(self):
        self.assertGreater(turn.BUDS_STAY_S, 6.0 + 1.0)  # the longest, read from a log with one-second stamps


class TapTurn(unittest.TestCase):
    """A turn started by the earbud key, with the button's times set by hand."""

    def setUp(self):
        self.taker = object.__new__(turn.Turn)
        self.taker.cfg = SimpleNamespace(early_end=False, hotwords=[])
        self.taker.talkover = SimpleNamespace(taken=None)
        self.taker.live = None
        self.taker.streamer = None
        self.taker.stop = threading.Event()
        self.taker.show = lambda mode: None
        self.taker.probe = callprobe.Probe(expected=False)  # no phone to wait for
        self.taker.tapped = SimpleNamespace(gone_at=0.0, tapped_at=time.monotonic())
        self.taker.transcribe = mock.Mock(return_value=("stop talking", "stop talking"))
        self.taker.act = mock.Mock(return_value=0.0)
        self.reads = 0
        patches = [mock.patch.object(turn, "in_call", return_value=False),
                   mock.patch.object(turn, "ptt_busy", return_value=False),
                   mock.patch.object(turn, "set_phase"), mock.patch.object(turn, "release_phase"),
                   mock.patch.object(turn, "log"), mock.patch.object(turn, "BUDS_STAY_S", STAY)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def reader(self, frames: int = 5, at: int = 0, then=lambda: None):
        """A mic that gives `frames` frames and ends, calling `then` on read number `at`."""
        def read():
            self.reads += 1
            if self.reads == at:
                then()
            return LOUD if self.reads <= frames else None
        return read

    def disconnect(self) -> None:
        self.taker.tapped.gone_at = time.monotonic()

    def dropped(self) -> None:
        turn.log.assert_any_call(turn.HANDSFREE_LOG, "earbuds disconnected right after the tap: dropped the recording")
        self.taker.act.assert_not_called()
        self.assertTrue(self.taker.dropped)

    def test_buds_that_leave_after_a_short_recording_send_nothing(self):
        # The case the log showed: the recording ended, then the buds went
        self.taker.read = self.reader()
        threading.Timer(STAY / 2, self.disconnect).start()
        self.assertIsNone(self.taker.take([], -60.0, Heard.WOKE))  # None: no window after it
        self.taker.transcribe.assert_called_once()
        self.dropped()

    def test_buds_that_leave_while_it_records_stop_the_recording(self):
        self.taker.read = self.reader(frames=1000, at=5, then=self.disconnect)
        self.assertIsNone(self.taker.take([], -60.0, Heard.WOKE))
        self.assertLess(self.reads, 10)
        self.taker.transcribe.assert_not_called()
        self.dropped()

    def test_a_real_taps_words_go_out_once_the_buds_have_stayed(self):
        self.taker.read = self.reader()
        self.assertEqual(self.taker.take([], -60.0, Heard.WOKE), 0.0)
        self.assertGreaterEqual(time.monotonic(), self.taker.tapped.tapped_at + STAY)
        self.taker.act.assert_called_once_with("stop talking", "stop talking", Heard.WOKE)
        self.assertFalse(self.taker.dropped)

    def test_a_recording_longer_than_the_hold_waits_no_more(self):
        self.taker.tapped.tapped_at = time.monotonic() - 60.0  # the key came a minute ago: they spoke at length
        self.taker.read = self.reader()
        began = time.monotonic()
        with mock.patch.object(turn, "BUDS_STAY_S", 30.0):
            self.assertEqual(self.taker.take([], -60.0, Heard.WOKE), 0.0)
        self.assertLess(time.monotonic() - began, 5.0)
        self.taker.act.assert_called_once()

    def test_a_recording_without_words_is_not_held(self):
        self.taker.transcribe.return_value = ("", "")
        self.taker.read = self.reader()
        began = time.monotonic()
        with mock.patch.object(turn, "BUDS_STAY_S", 30.0):
            self.taker.tapped.tapped_at = time.monotonic()
            self.taker.take([], -60.0, Heard.WOKE)
        self.assertLess(time.monotonic() - began, 5.0)
        self.taker.act.assert_called_once_with("", "", Heard.WOKE)

    def test_a_turn_not_started_by_a_tap_is_not_held(self):
        self.taker.tapped = None
        self.taker.read = self.reader()
        began = time.monotonic()
        with mock.patch.object(turn, "BUDS_STAY_S", 30.0):
            self.assertEqual(self.taker.take([], -60.0, Heard.WOKE), 0.0)
        self.assertLess(time.monotonic() - began, 5.0)
        self.taker.act.assert_called_once()

    def test_closing_hands_free_ends_the_wait(self):
        self.taker.read = self.reader()
        self.taker.stop.set()
        began = time.monotonic()
        with mock.patch.object(turn, "BUDS_STAY_S", 30.0):
            self.taker.tapped.tapped_at = time.monotonic()
            self.taker.take([], -60.0, Heard.WOKE)
        self.assertLess(time.monotonic() - began, 5.0)
        self.taker.act.assert_called_once()  # the buds were still there: sent, as before there was a wait
        self.assertFalse(self.taker.dropped)

    def test_the_log_says_when_a_taps_words_are_held(self):
        self.taker.read = self.reader()
        self.taker.take([], -60.0, Heard.WOKE)
        held = [call.args[1] for call in turn.log.call_args_list if "holding the words" in call.args[1]]
        self.assertEqual(len(held), 1)


if __name__ == "__main__":
    unittest.main()
