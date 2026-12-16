"""voice/secret_shapes.py: secret-looking values hidden from what reaches the phone."""

import unittest

from voice.secret_shapes import hidden


class Hidden(unittest.TestCase):
    def test_common_shapes_are_hidden(self):
        self.assertEqual(hidden("my token=abc123xyz ok"), "my token=[hidden] ok")
        self.assertEqual(hidden("password: s3cret!"), "password: [hidden]")
        self.assertEqual(hidden("postgres://bob:hunter2@db/x"), "postgres://bob:[hidden]@db/x")
        self.assertEqual(hidden("key ghp_abcdefghijklmnopqrstuvwxyz0123 end"), "key [hidden] end")
        self.assertEqual(hidden("-----BEGIN RSA PRIVATE KEY-----\nAAA\n-----END RSA PRIVATE KEY-----"), "[hidden]")
        self.assertEqual(hidden('{"api_key":"k 1","n":2}'), '{"api_key":[hidden],"n":2}')  # JSON: the value alone
        self.assertEqual(hidden(r'{"token":"a\"b c","n":2}'), '{"token":[hidden],"n":2}')  # an escaped quote in it

    def test_ordinary_text_is_left_alone(self):
        for text in ("normal text", "see https://example.com/a:b", "the token is ready"):
            self.assertEqual(hidden(text), text)
