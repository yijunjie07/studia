"""Persistence and session recovery checks, isolated from real user settings."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from core.settings import SettingsStore
from core.auth import AuthenticationExpired, PlatformUnavailable, authenticated_get
from mooc.api import AIMoocApi


class AuthenticationTests(unittest.TestCase):
    def test_both_platforms_restore_identity_without_sso_exchange(self):
        for cls, module, payload, attribute in (
            (AIMoocApi, "mooc.api", {"code": 200, "data": {"id": "user", "displayName": "用户"}}, "user_id"),
        ):
            with self.subTest(platform=module):
                session = Mock(headers={})
                session.get.return_value.status_code = 200
                session.get.return_value.json.return_value = payload
                with patch("core.api_client.create_session", return_value=session), patch.object(cls, "_get_access_token") as exchange:
                    client = cls(access_token="cached")
                exchange.assert_not_called()
                self.assertEqual(getattr(client, attribute), "user")
                self.assertEqual(session.headers["Authorization"], "Bearer cached")
                self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
                session.post.assert_not_called()

    def test_auth_expiry_distinguished_from_server_or_transport_failure(self):
        client = Mock(default_base_url="https://platform.example")
        for status, data, error in (
            (401, {}, AuthenticationExpired), (200, {"code": 401}, AuthenticationExpired),
            (200, {"code": "401"}, AuthenticationExpired), (403, {}, PlatformUnavailable),
            (503, {}, PlatformUnavailable), (200, {"code": 500}, PlatformUnavailable),
            (302, {}, PlatformUnavailable), (200, [], PlatformUnavailable),
        ):
            with self.subTest(status=status, data=data):
                client.session.get.return_value.status_code = status
                client.session.get.return_value.json.return_value = data
                with self.assertRaises(error):
                    authenticated_get(client, "/info")
        client.session.get.side_effect = requests.Timeout("secret-token")
        with self.assertRaises(PlatformUnavailable) as error:
            authenticated_get(client, "/info")
        self.assertNotIn("secret-token", str(error.exception))


class ConfigDirectoryTests(unittest.TestCase):
    def test_default_uses_studia_and_migrates_legacy_directory_once(self):
        from core.settings import config_directory
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STUDIA_CONFIG_DIR", None)
                os.environ.pop("ICVE_CONFIG_DIR", None)
                with patch("core.settings.os.name", "posix"), patch("core.settings.Path.home", return_value=home_path):
                    self.assertEqual(config_directory(), home_path / ".config" / "studia")
                    legacy = home_path / ".config" / "icve-ai-assistant"
                    legacy.mkdir(parents=True)
                    (legacy / "settings.json").write_text('{"version": 1, "confidence": 0.9}', encoding="utf-8")
                    migrated = config_directory()
                    self.assertEqual(migrated, home_path / ".config" / "studia")
                    self.assertFalse(legacy.exists())
                    self.assertEqual(SettingsStore(migrated).get("confidence"), 0.9)

    def test_env_overrides_prefer_studia_and_accept_legacy_var(self):
        from core.settings import config_directory
        with patch.dict(os.environ, {"STUDIA_CONFIG_DIR": "/tmp/studia-cfg", "ICVE_CONFIG_DIR": "/tmp/old-cfg"}, clear=False):
            self.assertEqual(config_directory(), Path("/tmp/studia-cfg"))
        with patch.dict(os.environ, {"ICVE_CONFIG_DIR": "/tmp/old-cfg"}, clear=False):
            os.environ.pop("STUDIA_CONFIG_DIR", None)
            self.assertEqual(config_directory(), Path("/tmp/old-cfg"))


if __name__ == "__main__":
    unittest.main()
