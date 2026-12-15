import os
import unittest
from unittest.mock import Mock, patch

from narrative.llm import LLMError, complete


class DeepSeekErrorTests(unittest.TestCase):
    def _call_with_response(self, status_code):
        response = Mock(status_code=status_code, ok=False, text="provider error")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "configured-key"}):
            with patch("narrative.llm.requests.post", return_value=response):
                with self.assertRaises(LLMError) as raised:
                    complete("test")
        return raised.exception

    def test_insufficient_balance_is_classified(self):
        error = self._call_with_response(402)
        self.assertEqual(error.reason, "insufficient_balance")

    def test_authentication_error_is_classified(self):
        error = self._call_with_response(401)
        self.assertEqual(error.reason, "authentication_failed")

    def test_rate_limit_is_classified(self):
        error = self._call_with_response(429)
        self.assertEqual(error.reason, "rate_limited")


if __name__ == "__main__":
    unittest.main()
