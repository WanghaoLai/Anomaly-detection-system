import os
import subprocess
import sys
import unittest
from pathlib import Path


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"


class SettingsStartupSecurityTests(unittest.TestCase):
    def _import_settings(self, **overrides):
        environment = os.environ.copy()
        environment.update({
            "JWT_SECRET_KEY": "test-only-secret-with-at-least-32-bytes",
            "JWT_ALGORITHM": "HS256",
            "CORS_ALLOWED_ORIGINS": "http://localhost:5173",
            **overrides,
        })
        return subprocess.run(
            [sys.executable, "-c", "import settings"],
            cwd=BACKEND_DIR,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_asymmetric_or_unsigned_jwt_algorithms_are_rejected(self):
        for algorithm in ("none", "RS256"):
            with self.subTest(algorithm=algorithm):
                result = self._import_settings(JWT_ALGORITHM=algorithm)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("JWT_ALGORITHM", result.stderr)

    def test_supported_hmac_algorithm_is_accepted(self):
        result = self._import_settings(JWT_ALGORITHM="HS512")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_credentialed_cors_wildcard_is_rejected(self):
        result = self._import_settings(CORS_ALLOWED_ORIGINS="*")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CORS_ALLOWED_ORIGINS", result.stderr)
