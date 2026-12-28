"""Offline regression tests for publication descriptions."""
import io
import unittest
from unittest.mock import patch

from src import publication, publication_pr


class DescriptionTests(unittest.TestCase):
    def test_boundary_and_pr_subject(self):
        for length in (79, 80, 98, 119, 120, 121):
            with self.subTest(length=length):
                value = ("Review operator access " * 6)[:length].rstrip().ljust(length, "a")
                allowed = length <= 120
                self.assertEqual(publication._description_error(value) is None, allowed)
                match = publication_pr._COMMIT_SUBJECT.fullmatch("ai-proj:20-" + value)
                self.assertEqual(match.group(1) if match else None, value if allowed else None)

    def test_original_description(self):
        value = "Implement Google OIDC operator authentication and role-based authorisation for Kubernetes AI Agent"
        self.assertIsNone(publication._description_error(value))

    def test_invalid_and_sensitive(self):
        for value in (None, "", " ", "-start", "bad:format", "two\nlines"):
            self.assertIsNotNone(publication._description_error(value))
        with patch.object(publication, "has_secret", return_value=True):
            self.assertIn("sensitive", publication._description_error("Review changes"))

    def test_retry_without_echo_or_recommendation(self):
        answers = ["", "x" * 121, "bad:format", "Private example", "  Reviewed change  "]
        with patch("builtins.input", side_effect=answers) as prompt, \
                patch.object(publication, "has_secret", side_effect=[True, False]), \
                patch.object(publication, "_recommend") as recommend, \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(publication._read_description(), "Reviewed change")
            self.assertEqual(prompt.call_count, 5)
            self.assertNotIn("Private example", errors.getvalue())
            self.assertIn("120", errors.getvalue())
            recommend.assert_not_called()

    def test_cancel(self):
        for exc in (EOFError, KeyboardInterrupt):
            with patch("builtins.input", side_effect=exc), self.assertRaises(exc):
                publication._read_description()
