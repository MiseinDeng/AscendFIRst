import unittest

from ascendfirst.providers import _DONE, ProviderError, _openai_stream


class OpenAIStreamUsageTests(unittest.TestCase):
    def setUp(self):
        self.content = {"choices": [{"index": 0, "delta": {"content": "Answer", "reasoning": "Reason"}}]}
        self.finish = {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]}
        self.empty_choice = {"index": 0, "delta": {}}
        self.usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        self.usage_tail = {"choices": [self.empty_choice], "usage": self.usage}

    def test_accepts_empty_choice_and_standard_usage_tails(self):
        for tail in (
            self.usage_tail,
            {**self.usage_tail, "choices": [{**self.empty_choice, "finish_reason": None}]},
            {"choices": [], "usage": self.usage},
        ):
            with self.subTest(tail=tail):
                result = _openai_stream([self.content, self.finish, tail, _DONE])
                self.assertEqual(result, {
                    "choices": [{"message": {"content": "Answer", "reasoning_content": "Reason", "tool_calls": []},
                                 "finish_reason": "stop"}],
                    "usage": self.usage,
                })

    def test_rejects_other_choices_after_finish(self):
        for tail in (
            {"choices": [self.empty_choice]},
            {**self.usage_tail, "usage": {}},
            {**self.usage_tail, "choices": [self.empty_choice, self.empty_choice]},
            {**self.usage_tail, "choices": [{"index": 0}]},
            *(
                {**self.usage_tail, "choices": [{**self.empty_choice, **changes}]}
                for changes in (
                    {"index": 1}, {"index": False}, {"index": 0.0}, {"finish_reason": "stop"},
                    {"delta": None}, {"delta": {"content": "extra"}}, {"delta": {"reasoning": "extra"}},
                    {"delta": {"tool_calls": []}}, {"delta": {"refusal": "refused"}},
                    {"logprobs": {"content": []}},
                )
            ),
        ):
            with self.subTest(tail=tail):
                with self.assertRaisesRegex(ProviderError, "Unexpected model stream choice"):
                    _openai_stream([self.content, self.finish, tail, _DONE])

    def test_rejects_a_second_usage_tail_with_a_choice(self):
        with self.assertRaisesRegex(ProviderError, "Unexpected model stream choice"):
            _openai_stream([self.content, self.finish, self.usage_tail, self.usage_tail, _DONE])

    def test_usage_tail_cannot_replace_successful_finish_or_done(self):
        truncated = {"choices": [{"index": 0, "finish_reason": "length", "delta": {}}]}
        for events, message in (
            ([self.content, self.usage_tail, _DONE], "did not complete successfully"),
            ([self.content, self.finish, self.usage_tail], "did not complete successfully"),
            ([self.content, truncated, self.usage_tail, _DONE], "Unexpected model stream choice"),
        ):
            with self.subTest(events=events):
                with self.assertRaisesRegex(ProviderError, message):
                    _openai_stream(events)
