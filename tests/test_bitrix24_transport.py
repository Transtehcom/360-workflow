"""Ошибки TLS не повторяются и не раскрывают секрет вебхука."""
import ssl
import unittest
import urllib.error
from unittest.mock import patch

from app.bitrix24 import B24Error, Bitrix24


class TLSFailureTest(unittest.TestCase):
    def test_create_requests_are_not_replayed_after_a_lost_response(self):
        for method in ("sonet_group.create", "tasks.task.add"):
            with self.subTest(method=method), \
                    patch("app.bitrix24.urllib.request.urlopen", side_effect=TimeoutError) as request, \
                    patch("app.bitrix24.time.sleep"):
                with self.assertRaises(B24Error):
                    Bitrix24({"webhook": "https://portal.example/rest/1/token/"}).call(method)
                request.assert_called_once()

    def test_certificate_failures(self):
        url = "https://portal.example/rest/1/secret-token/"
        for wrapped in (False, True):
            for code in (62, 10, 20):
                with self.subTest(wrapped=wrapped, code=code):
                    error = ssl.SSLCertVerificationError(1, url)
                    error.verify_code = code
                    failure = urllib.error.URLError(error) if wrapped else error
                    with patch("app.bitrix24.urllib.request.urlopen", side_effect=failure) as request, \
                            patch("app.bitrix24.time.sleep") as sleep:
                        with self.assertRaises(B24Error) as caught:
                            Bitrix24({"webhook": url}).call("profile")
                    message = str(caught.exception)
                    self.assertIn("portal.example", message)
                    self.assertIn("перезапустите", message)
                    self.assertNotIn("secret-token", message)
                    self.assertIn("другого домена" if code == 62 else "не прошёл проверку", message)
                    request.assert_called_once()
                    sleep.assert_not_called()

    def test_transient_failure_still_retries(self):
        with patch("app.bitrix24.urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")) as request, \
                patch("app.bitrix24.time.sleep") as sleep:
            with self.assertRaises(B24Error):
                Bitrix24({"webhook": "https://portal.example/rest/1/token/"}).call("profile")
        self.assertEqual(request.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
