"""Tests for backward-compatible Runtime Session build identity."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from protocol import FrameType
from build_identity import evaluate_build_identity
from runtime_session_protocol import (
    CLIENT_VERSION,
    SessionProtocolError,
    make_session_capabilities,
    validate_session_envelope,
)


VALID_IDENTITY = {
    "build_commit": "a" * 40,
    "build_version": CLIENT_VERSION,
    "build_timestamp": "2026-11-26T02:30:00Z",
    "build_platform": "windows-x64",
}


class RuntimeSessionBuildIdentityTests(unittest.TestCase):
    def test_capabilities_include_source_build_defaults(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001"
        )
        identity = message["payload"]["build_identity"]
        self.assertEqual(identity["build_commit"], "unknown")
        self.assertEqual(identity["build_version"], CLIENT_VERSION)
        self.assertEqual(identity["build_timestamp"], "unknown")
        self.assertEqual(identity["build_platform"], "unknown")
        validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_capabilities_advertise_build_identity(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity=VALID_IDENTITY,
        )
        self.assertEqual(message["payload"]["build_identity"], VALID_IDENTITY)
        validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_legacy_peer_without_build_identity_remains_valid(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity=VALID_IDENTITY,
        )
        del message["payload"]["build_identity"]
        validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_empty_build_identity_is_rejected(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity={},
        )
        with self.assertRaises(SessionProtocolError):
            validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_invalid_build_commit_is_rejected(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity={**VALID_IDENTITY, "build_commit": "not-a-commit"},
        )
        with self.assertRaises(SessionProtocolError):
            validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_invalid_build_timestamp_is_rejected(self):
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity={**VALID_IDENTITY, "build_timestamp": "yesterday"},
        )
        with self.assertRaises(SessionProtocolError):
            validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)

    def test_missing_identity_field_is_rejected(self):
        identity = dict(VALID_IDENTITY)
        identity.pop("build_platform")
        message = make_session_capabilities(
            "00000000-0000-4000-8000-000000000001",
            build_identity=identity,
        )
        with self.assertRaises(SessionProtocolError):
            validate_session_envelope(FrameType.SESSION_CAPABILITIES, message)


    def test_matching_full_commits_are_match(self):
        result = evaluate_build_identity(VALID_IDENTITY, dict(VALID_IDENTITY))
        self.assertEqual(result["status"], "match")
        self.assertEqual(result["reason"], "build_commit_match")
        self.assertEqual(result["differences"], [])

    def test_different_full_commits_are_mismatch(self):
        peer = {**VALID_IDENTITY, "build_commit": "b" * 40}
        result = evaluate_build_identity(VALID_IDENTITY, peer)
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["reason"], "build_commit_mismatch")

    def test_unknown_on_both_sides_is_unverified_not_match(self):
        unknown = {
            "build_commit": "unknown",
            "build_version": CLIENT_VERSION,
            "build_timestamp": "unknown",
            "build_platform": "unknown",
        }
        result = evaluate_build_identity(unknown, dict(unknown))
        self.assertEqual(result["status"], "unverified")
        self.assertIn("local_build_commit_unavailable", result["reason"])
        self.assertIn("peer_build_commit_unavailable", result["reason"])

    def test_missing_legacy_peer_identity_is_unverified(self):
        result = evaluate_build_identity(VALID_IDENTITY, None)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "peer_build_commit_unavailable")

    def test_missing_local_identity_is_unverified(self):
        result = evaluate_build_identity(None, VALID_IDENTITY)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "local_build_commit_unavailable")

    def test_invalid_peer_commit_values_are_unverified(self):
        for value in (None, "", "unknown", "a" * 39, "A" * 40, "g" * 40):
            with self.subTest(commit=value):
                peer = {**VALID_IDENTITY, "build_commit": value}
                result = evaluate_build_identity(VALID_IDENTITY, peer)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["reason"], "peer_build_commit_unavailable")

    def test_diagnostic_field_differences_do_not_change_match(self):
        peer = {
            **VALID_IDENTITY,
            "build_version": "airbridge-dev",
            "build_timestamp": "2026-11-27T00:00:00Z",
            "build_platform": "windows-arm64",
        }
        result = evaluate_build_identity(VALID_IDENTITY, peer)
        self.assertEqual(result["status"], "match")
        self.assertEqual(
            result["reason"],
            "build_commit_match;diagnostic_fields_differ",
        )
        self.assertEqual(
            result["differences"],
            ["build_version", "build_timestamp", "build_platform"],
        )

    def test_version_and_platform_differences_do_not_create_mismatch(self):
        peer = {
            **VALID_IDENTITY,
            "build_version": "older-version",
            "build_platform": "linux-x64",
        }
        result = evaluate_build_identity(VALID_IDENTITY, peer)
        self.assertEqual(result["status"], "match")
        self.assertEqual(result["differences"], ["build_version", "build_platform"])



class BuildIdentityGenerationRegressionTests(unittest.TestCase):
    def test_writer_preserves_api_and_updates_only_build_constants(self):
        repository_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="airbridge-build-identity-") as temp:
            temp_root = Path(temp)
            (temp_root / "scripts").mkdir()
            shutil.copy2(repository_root / "build_identity.py", temp_root / "build_identity.py")
            shutil.copy2(
                repository_root / "scripts" / "write_build_identity.py",
                temp_root / "scripts" / "write_build_identity.py",
            )

            commit = "c" * 40
            timestamp = "2026-12-01T08:30:00Z"
            platform = "windows-x64"
            writer = temp_root / "scripts" / "write_build_identity.py"
            result = subprocess.run(
                [
                    sys.executable, str(writer),
                    "--commit", commit,
                    "--timestamp", timestamp,
                    "--platform", platform,
                ],
                cwd=temp_root,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(
                result.returncode, 0,
                msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )

            verification = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    """
from typing import Any, Dict
from build_identity import (
    BUILD_COMMIT, BUILD_VERSION, BUILD_TIMESTAMP, BUILD_PLATFORM,
    get_build_identity, evaluate_build_identity, _is_verified_commit,
)
assert BUILD_COMMIT == "cccccccccccccccccccccccccccccccccccccccc"
assert BUILD_VERSION == "airbridge-v2.4"
assert BUILD_TIMESTAMP == "2026-12-01T08:30:00Z"
assert BUILD_PLATFORM == "windows-x64"
assert _is_verified_commit(BUILD_COMMIT)
assert get_build_identity() == {
    "build_commit": BUILD_COMMIT,
    "build_version": BUILD_VERSION,
    "build_timestamp": BUILD_TIMESTAMP,
    "build_platform": BUILD_PLATFORM,
}
local = get_build_identity()
assert evaluate_build_identity(local, dict(local))["status"] == "match"
peer = dict(local, build_commit="dddddddddddddddddddddddddddddddddddddddd")
assert evaluate_build_identity(local, peer)["status"] == "mismatch"
unknown = dict(local, build_commit="unknown")
assert evaluate_build_identity(unknown, unknown)["status"] == "unverified"
assert evaluate_build_identity(local, None)["status"] == "unverified"
assert evaluate_build_identity.__annotations__["return"] == Dict[str, Any]
""",
                ],
                cwd=temp_root,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(
                verification.returncode, 0,
                msg=f"stdout:\n{verification.stdout}\nstderr:\n{verification.stderr}",
            )

    def test_writer_fails_closed_when_required_constant_is_missing(self):
        repository_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="airbridge-build-identity-invalid-") as temp:
            temp_root = Path(temp)
            (temp_root / "scripts").mkdir()
            source = (repository_root / "build_identity.py").read_text(encoding="utf-8")
            source = source.replace('BUILD_PLATFORM = "unknown"\n', "")
            identity_path = temp_root / "build_identity.py"
            identity_path.write_text(source, encoding="utf-8")
            original = identity_path.read_bytes()
            shutil.copy2(
                repository_root / "scripts" / "write_build_identity.py",
                temp_root / "scripts" / "write_build_identity.py",
            )

            result = subprocess.run(
                [
                    sys.executable,
                    str(temp_root / "scripts" / "write_build_identity.py"),
                    "--commit", "c" * 40,
                    "--timestamp", "2026-12-01T08:30:00Z",
                    "--platform", "windows-x64",
                ],
                cwd=temp_root,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("BUILD_PLATFORM", result.stderr)
            self.assertEqual(identity_path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
