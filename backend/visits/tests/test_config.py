"""Tests for backend/visits/config.py."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import (  # noqa: E402
    ConfigError,
    describe_config,
    load_config,
    load_or_create_salt,
    normalize_origin,
    parse_origins,
)


class NormalizeOriginTests(unittest.TestCase):
    def test_lowercases_host_and_drops_trailing_slash(self):
        self.assertEqual(
            normalize_origin("https://Example.COM/"), "https://example.com"
        )

    def test_drops_default_ports(self):
        self.assertEqual(
            normalize_origin("https://example.com:443"), "https://example.com"
        )
        self.assertEqual(
            normalize_origin("http://example.com:80/"), "http://example.com"
        )

    def test_keeps_non_default_port(self):
        self.assertEqual(
            normalize_origin("http://localhost:8000"),
            "http://localhost:8000",
        )

    def test_strips_trailing_dns_dot(self):
        self.assertEqual(
            normalize_origin("https://example.com."), "https://example.com"
        )

    def test_keeps_ipv6_brackets(self):
        self.assertEqual(
            normalize_origin("https://[::1]:8443"), "https://[::1]:8443"
        )

    def test_rejects_path(self):
        with self.assertRaises(ConfigError):
            normalize_origin("https://example.com/page")

    def test_rejects_query_and_fragment(self):
        with self.assertRaises(ConfigError):
            normalize_origin("https://example.com?x=1")
        with self.assertRaises(ConfigError):
            normalize_origin("https://example.com#x")

    def test_rejects_credentials(self):
        with self.assertRaises(ConfigError):
            normalize_origin("https://user:pass@example.com")

    def test_rejects_non_http_scheme(self):
        with self.assertRaises(ConfigError):
            normalize_origin("ftp://example.com")

    def test_rejects_bad_port(self):
        with self.assertRaises(ConfigError):
            normalize_origin("https://example.com:99999")

    def test_rejects_empty_and_non_string(self):
        with self.assertRaises(ConfigError):
            normalize_origin("   ")
        with self.assertRaises(ConfigError):
            normalize_origin(None)  # type: ignore[arg-type]


class ParseOriginsTests(unittest.TestCase):
    def test_splits_trims_and_deduplicates(self):
        origins = parse_origins(
            "https://Example.com/, http://localhost:8000, https://example.com:443"
        )
        self.assertEqual(
            origins,
            frozenset({"https://example.com", "http://localhost:8000"}),
        )

    def test_requires_an_origin(self):
        with self.assertRaises(ConfigError):
            parse_origins("")
        with self.assertRaises(ConfigError):
            parse_origins(" , ")


class LoadConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.env = {
            "VISITS_ALLOWED_ORIGINS": "https://site.example",
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_defaults(self):
        config = load_config(env=self.env, base_dir=self.base_dir)
        self.assertEqual(config.bind, "127.0.0.1")
        self.assertEqual(config.port, 8090)
        self.assertEqual(config.data_dir, (self.base_dir / "data").resolve())
        self.assertEqual(config.salt_file, config.data_dir / "salt")
        self.assertEqual(config.allowed_origins, frozenset({"https://site.example"}))
        self.assertFalse(config.trust_proxy)
        self.assertEqual(config.retention_days, 90)
        self.assertEqual(config.max_unique_hashes, 200000)

    def test_env_overrides(self):
        env = dict(self.env)
        env.update(
            {
                "VISITS_BIND": "::1",
                "VISITS_PORT": "9001",
                "VISITS_DATA_DIR": str(self.base_dir / "state"),
                "VISITS_SALT_FILE": str(self.base_dir / "state/custom.salt"),
                "VISITS_TRUST_PROXY": "true",
                "VISITS_RETENTION_DAYS": "7",
                "VISITS_MAX_UNIQUE_HASHES": "5000",
            }
        )
        config = load_config(env=env, base_dir=self.base_dir)
        self.assertEqual(config.bind, "::1")
        self.assertEqual(config.port, 9001)
        self.assertEqual(config.data_dir, (self.base_dir / "state").resolve())
        self.assertEqual(config.salt_file, (self.base_dir / "state/custom.salt").resolve())
        self.assertTrue(config.trust_proxy)
        self.assertEqual(config.retention_days, 7)
        self.assertEqual(config.max_unique_hashes, 5000)

    def test_missing_allowlist_is_an_error(self):
        with self.assertRaises(ConfigError):
            load_config(env={}, base_dir=self.base_dir)

    def test_invalid_values_are_errors(self):
        cases = [
            ("VISITS_PORT", "0"),
            ("VISITS_PORT", "70000"),
            ("VISITS_PORT", "abc"),
            ("VISITS_TRUST_PROXY", "sometimes"),
            ("VISITS_RETENTION_DAYS", "0"),
            ("VISITS_RETENTION_DAYS", "4000"),
            ("VISITS_MAX_UNIQUE_HASHES", "10"),
        ]
        for name, value in cases:
            env = dict(self.env)
            env[name] = value
            with self.subTest(name=name, value=value):
                with self.assertRaises(ConfigError):
                    load_config(env=env, base_dir=self.base_dir)

    def test_describe_config_has_no_salt_value(self):
        config = load_config(env=self.env, base_dir=self.base_dir)
        summary = describe_config(config)
        self.assertIn("allowed origins: https://site.example", summary)
        self.assertNotIn("salt value", summary)


class SaltTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "salt"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_creates_and_reuses_salt(self):
        first = load_or_create_salt(self.path)
        second = load_or_create_salt(self.path)
        self.assertEqual(len(first), 32)
        self.assertEqual(first, second)
        raw = self.path.read_text(encoding="ascii").strip()
        self.assertEqual(len(raw), 64)
        if os.name == "posix":
            mode = stat.S_IMODE(self.path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_invalid_salt_file_is_an_error(self):
        self.path.write_text("not-hex\n", encoding="ascii")
        with self.assertRaises(ConfigError):
            load_or_create_salt(self.path)

    def test_empty_salt_file_is_an_error(self):
        self.path.write_text("", encoding="ascii")
        with self.assertRaises(ConfigError):
            load_or_create_salt(self.path)


if __name__ == "__main__":
    unittest.main()
