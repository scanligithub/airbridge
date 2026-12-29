# -*- coding: utf-8 -*-
"""Tests for build_identity protocol/app version split (PR-B2a)."""
from __future__ import annotations

import unittest

import build_identity


class BuildIdentitySplitTests(unittest.TestCase):
    def test_protocol_and_app_version_split_preserves_wire_contract(self):
        self.assertEqual(build_identity.PROTOCOL_VERSION, "airbridge-v2.4")
        self.assertEqual(build_identity.APP_VERSION, "2.5.0")
        self.assertEqual(build_identity.BUILD_VERSION, build_identity.PROTOCOL_VERSION)

        # Wire identity MUST retain the exact 4 Runtime Session v1 keys.
        wire = build_identity.get_build_identity()
        self.assertEqual(
            set(wire.keys()),
            {"build_commit", "build_version", "build_timestamp", "build_platform"},
        )
        self.assertEqual(wire["build_version"], "airbridge-v2.4")

        # Diagnostic app identity explicitly separates protocol_version & app_version.
        diag = build_identity.get_app_identity()
        self.assertEqual(diag["protocol_version"], "airbridge-v2.4")
        self.assertEqual(diag["app_version"], "2.5.0")
        self.assertEqual(diag["build_version"], "airbridge-v2.4")


if __name__ == "__main__":
    unittest.main()
