#!/usr/bin/env python3
"""The direct retry is not started when it could only time out."""
import unittest

import controller


class DirectFallbackBudgetTest(unittest.TestCase):
    def test_enough_time_keeps_the_retry(self):
        self.assertEqual(controller.direct_fallback_skip([], 1.5, 1.5), (False, None))

    def test_an_empty_answer_stays_an_honest_zero(self):
        self.assertEqual(controller.direct_fallback_skip([("facet:0", {"results": []})], 0.4, 1.5), (True, None))

    def test_every_facet_failing_is_still_a_failure_with_a_reason(self):
        for responses in ([], [("stable_guidance_direct_policies", {"results": [{"id": "p"}]})],
                          [("official_graph_closure", {"results": []})]):
            skipped, failure = controller.direct_fallback_skip(responses, 0.4, 1.5)
            self.assertTrue(skipped)
            self.assertIn("0.4s left", failure)

    def test_negative_remaining_time_is_shown_as_zero(self):
        self.assertIn("0.0s left", controller.direct_fallback_skip([], -3, 1.5)[1])


if __name__ == "__main__":
    unittest.main()
