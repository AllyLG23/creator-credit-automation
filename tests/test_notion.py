import sys
import types
import unittest

try:
    import httpx  # noqa: F401
except ModuleNotFoundError:
    httpx = types.ModuleType("httpx")
    httpx.AsyncClient = object
    httpx.TimeoutException = TimeoutError
    httpx.NetworkError = OSError
    sys.modules["httpx"] = httpx

from credit_worker.notion import NotionClient


class NotionPropertyTests(unittest.TestCase):
    def payload(self, kind, value):
        schema = {"properties": {"Value": {"type": kind}}}
        return NotionClient.property_payload(None, schema, "Value", value)

    def test_empty_optional_contact_fields_are_null(self):
        for kind in ("url", "email", "phone_number"):
            with self.subTest(kind=kind):
                self.assertEqual(self.payload(kind, ""), {kind: None})
                self.assertEqual(self.payload(kind, None), {kind: None})

    def test_nonempty_url_is_preserved(self):
        url = "https://www.themoviedb.org/movie/348"
        self.assertEqual(self.payload("url", url), {"url": url})

    def test_number_and_checkbox_are_unchanged(self):
        self.assertEqual(self.payload("number", 0), {"number": 0})
        self.assertEqual(self.payload("checkbox", False), {"checkbox": False})


if __name__ == "__main__":
    unittest.main()
