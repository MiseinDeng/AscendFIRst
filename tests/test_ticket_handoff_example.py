"""Exercise both public handoff examples without a model service or accelerator."""

import unittest

from examples.ticket_handoff.__main__ import run


class TicketHandoffExample(unittest.TestCase):
    def test_draft_can_travel_with_or_without_session_history(self):
        for resume, expected_sessions in [(False, 2), (True, 1)]:
            with self.subTest(resume=resume):
                self.assertEqual(run(resume), (expected_sessions, resume, 24, 12))
