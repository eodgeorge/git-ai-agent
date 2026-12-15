"""Offline coverage for publication and evidence classification."""

import unittest

from src.publication_repo import publication_risk
from src.security import filtered_text, safe_label


class RuntimeTests(unittest.TestCase):
    def test_proven_bindings(self):
        for source in (
            "service_token = secrets.token_hex(32)",
            "password = (\n secrets.token_urlsafe(48)\n)",
            'token = os.environ["APP_TOKEN"]',
            'token = os.environ.get("APP_TOKEN", None)',
            'token = os.getenv("APP_TOKEN", "")',
            "class Options:\n    api_key: str = field(repr=False)",
            "def client(auth=None, *, token: str = None): pass",
            "def client(token: str): pass",
            'client(auth=AuthSettings(\n issuer_url=AnyHttpUrl(endpoint.origin),\n resource_server_url=None, required_scopes=["files:read"]) if endpoint else None)',
            'value = secrets.token_hex(32)\nauth = {"Authorization": f"Bearer {value}"}',
            'value = os.environ["API_TOKEN"]\nalias = value\npassword = alias',
            'call(headers={"Authorization": f"Bearer {secrets.token_hex(32)}"})',
            "options = dict(max_request_body_size=16384)",
        ):
            with self.subTest(source=source):
                raw = source.encode()
                self.assertIsNone(publication_risk("pkg/code.py", raw))
                self.assertEqual(filtered_text(raw, path="pkg/code.py"), (source, None))
                diff = "@@ -0,0 +1,1 @@\n+" + source.replace("\n", "\n+")
                self.assertEqual(
                    filtered_text(diff.encode(), path="pkg/code.py", diff=True)[0], diff
                )

    def test_unsafe_bindings(self):
        for source in (
            'token = secrets.token_hex(32) + "hidden"',
            'token = secrets.token_hex("hidden")',
            'token = os.getenv(\n "APP_TOKEN",\n "hidden")',
            'password = os.environ["APP_TOKEN"] or "hidden"',
            'api_key: str = field(repr=False, default="hidden")',
            'def client(auth="hidden"): pass',
            'client(auth=AuthSettings(issuer_url=AnyHttpUrl("hidden")))',
            'auth = AuthSettings(required_scopes=["files:read"], password="hidden")',
            'auth = AuthSettings(issuer_url=url) if endpoint else "hidden"',
            'auth = {"Authorization": f"Bearer {server.token}hidden"}',
            'headers = {"Authorization": f"Bearer {fetch()}"}',
            'headers = {"Authorization": "short"}',
            'token = secrets.token_hex(32)\npassword = "hidden"',
            'token = os.getenv("TOKEN")\nurl = "https://user:pass@example.invalid"',
        ):
            with self.subTest(source=source):
                raw = source.encode()
                self.assertEqual(
                    (publication_risk("code.py", raw) or (None,))[0], "blocked"
                )
                self.assertIsNone(filtered_text(raw, path="code.py")[0])

    def test_other_indicators_remain_restricted(self):
        for source in (
            "token = load()",
            'token = secrets.token_hex(32)\nwrite("token=marker")',
            "token = secrets.token_hex(32)\nprint(token)",
            'logging.info({"Authorization": f"Bearer {session.token}"})',
            'token = secrets.token_hex(32)\nvalue = "Abc1234567890xyzABCDEFGHIJ"',
        ):
            with self.subTest(source=source):
                self.assertIsNotNone(publication_risk("code.py", source.encode()))
                self.assertIsNone(filtered_text(source.encode(), path="code.py")[0])

    def test_shell(self):
        source = b"""export SERVICE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" """
        self.assertIsNone(publication_risk("guide.md", source))
        self.assertEqual(filtered_text(source, path="guide.md")[0], source.decode())
        for raw in (
            source.replace(b"32", b"seed"),
            source.replace(b'="', b'="prefix'),
            source + b"; echo $SERVICE_TOKEN",
            source + b'\necho "${SERVICE_TOKEN}"',
            source + b'\necho "$USER $SERVICE_TOKEN"',
            source.replace(b"SERVICE_TOKEN", b"VALUE") + b'\necho "$USER $VALUE"',
            source + b'\nprintf "%s" "$USER" ' + b"\\\n" + b'"$SERVICE_TOKEN"',
            source + b'\nprintf "%s" "$USER" "$HOME" "${SERVICE_TOKEN}"',
            source + b'\nlogger "$USER" "${SERVICE_TOKEN:-missing}"',
        ):
            self.assertEqual(
                (publication_risk("guide.md", raw) or (None,))[0], "blocked"
            )
            self.assertIsNone(filtered_text(raw, path="guide.md")[0])

    def test_diff_context_must_be_safe_on_both_sides(self):
        diff = b'@@ -1,3 +1,3 @@\n token = (\n- "hidden"\n+ secrets.token_hex(32)\n )\n'
        self.assertIsNone(filtered_text(diff, path="module.py", diff=True)[0])

    def test_path_components(self):
        path = "src/v2_connector/transport_settings.py"
        self.assertEqual(safe_label(path, 1), path)
        self.assertNotEqual(safe_label(path, 0), path)
        self.assertIsNone(filtered_text(path.encode())[0])
        self.assertNotEqual(
            safe_label("src/Abc1234567890xyzABCDEFGHIJ.py", 1),
            "src/Abc1234567890xyzABCDEFGHIJ.py",
        )

    def test_local_literals_are_blocked(self):
        for source in (
            'value = "synthetic-pass"\npassword = value',
            'value = "synthetic-pass"\nheaders = {"Authorization": f"Bearer {value}"}',
            'value = "synthetic-pass"\nheaders["Authorization"] = f"Bearer {value}"',
            'value = "synthetic-pass"\nalias = value\nclient(auth=alias)',
            'def client():\n    value: str = "synthetic-pass"\n    token = value',
            'value = "synthetic-pass"; api_key = value',
        ):
            with self.subTest(source=source):
                self.check_protection(source, "blocked")

    def test_unknown_origins_are_restricted(self):
        for source in (
            "token = unknown",
            "value = load()\npassword = value",
            'auth = {"Authorization": f"Bearer {server.token}"}',
            "value = secrets.token_hex(32)\nvalue = other\napi_key = value",
            "if flag:\n    value = secrets.token_hex(32)\npassword = value",
            "def load():\n    value = secrets.token_hex(32)\npassword = value",
            "v0 = secrets.token_hex(32)\n"
            + "".join(f"v{i} = v{i - 1}\n" for i in range(1, 10))
            + "password = v9",
        ):
            with self.subTest(source=source):
                self.check_protection(source, "review")

    def test_opaque_configuration_and_headers(self):
        for source in (
            'headers = {"X-Session": "AB7C_XYZWKLPQ_MNOPQRS_VZTR"}',
            'config = {"option": "max_request_body_size=16384"}',
            'headers = {"X-Session": "src/v2_connector/transport_settings.py"}',
            'config = {"key": "q9mfx839w47r/z28ldk518efn.py"}',
        ):
            with self.subTest(source=source):
                self.check_protection(source, "review")

    def test_opaque_path_components(self):
        for path in (
            "q9mfx839w47r/z28ldk518efn.py",
            "q9mfx839w47r.py",
            "src/ab12cd34ef56gh78ij90klmn/main.py",
        ):
            self.assertNotEqual(safe_label(path, 1), path)
            self.assertEqual((publication_risk(path, b"") or (None,))[0], "review")

    def check_protection(self, source: str, expected: str):
        raw = source.encode()
        self.assertEqual((publication_risk("client.py", raw) or (None,))[0], expected)
        self.assertIsNone(filtered_text(raw, path="client.py")[0])
        diff = "@@ -0,0 +1,1 @@\n+" + source.replace("\n", "\n+")
        self.assertIsNone(filtered_text(diff.encode(), path="client.py", diff=True)[0])
