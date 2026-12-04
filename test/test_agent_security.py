from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from agent_security import (
    AgentAuthenticationError,
    AgentAuthorizationError,
    AgentPrincipal,
    AgentSecurityError,
    AgentSecurityStore,
)


class AgentSecurityStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = AgentSecurityStore(str(Path(self.temp.name) / "security.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_workspace_owner_tombstone_is_not_reactivated_by_open_replay(self):
        workspace_id = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        self.assertTrue(self.store.bind_workspace_owner(workspace_id, "owner-agent"))
        self.assertTrue(self.store.close_workspace_owner(workspace_id, "owner-agent"))
        self.assertFalse(self.store.bind_workspace_owner(workspace_id, "owner-agent"))
        self.assertEqual(self.store.get_workspace_owner(workspace_id)["status"], "closed")
        with self.assertRaises(AgentAuthorizationError):
            self.store.bind_workspace_owner(workspace_id, "other-agent")

    def test_token_scope_update_applies_to_same_bearer_token_immediately(self):
        issued = self.store.issue_token("scope-agent", ["runtime.read"])
        before = self.store.authenticate("Bearer " + issued["token"])
        self.assertFalse(before.allows("fs.workspace.open"))
        updated = self.store.update_token_scopes(issued["token_id"], ["runtime.read", "fs.workspace.open"])
        after = self.store.authenticate("Bearer " + issued["token"])
        self.assertEqual(set(after.scopes), {"runtime.read", "fs.workspace.open"})
        self.assertEqual(updated["token_id"], issued["token_id"])
        self.assertEqual(self.store.list_audit(agent_id="scope-agent", limit=1)[0]["reason_code"], "AGENT_TOKEN_SCOPES_UPDATED")

    def test_issue_token_and_authenticate_returns_server_side_identity(self):
        issued = self.store.issue_token(
            "OpenCode",
            ["runtime.read", "request.read"],
            label="OpenCode Desktop",
        )
        principal = self.store.authenticate("Bearer " + issued["token"])
        self.assertEqual(principal.agent_id, "opencode")
        self.assertEqual(set(principal.scopes), {"runtime.read", "request.read"})
        self.assertNotIn("token", self.store.list_tokens()[0])
        audit = self.store.list_audit(agent_id="opencode", limit=5)
        self.assertEqual(audit[0]["decision"], "issued")
        self.assertEqual(audit[0]["reason_code"], "AGENT_TOKEN_ISSUED")


    def test_provision_can_atomically_reject_an_existing_active_credential(self):
        first = self.store.issue_token("single-agent", ["runtime.read"])
        with self.assertRaisesRegex(
            AgentSecurityError, "already has an active credential"
        ):
            self.store.issue_token(
                "single-agent",
                ["runtime.read"],
                reject_if_active=True,
            )
        self.assertEqual(len(self.store.list_tokens("single-agent")), 1)
        self.assertTrue(self.store.revoke_token(first["token_id"]))
        replacement = self.store.issue_token(
            "single-agent",
            ["runtime.read"],
            reject_if_active=True,
        )
        self.assertEqual(len(self.store.list_tokens("single-agent")), 2)
        self.assertTrue(self.store.authenticate("Bearer " + replacement["token"]))

    def test_invalid_or_missing_bearer_is_rejected(self):
        for header in (None, "", "Basic abc", "Bearer malformed"):
            with self.subTest(header=header):
                with self.assertRaises(AgentAuthenticationError):
                    self.store.authenticate(header)

    def test_revoked_token_is_rejected_immediately(self):
        issued = self.store.issue_token("antigravity", ["runtime.read"])
        self.assertTrue(self.store.revoke_token(issued["token_id"]))
        audit = self.store.list_audit(agent_id="antigravity", limit=5)
        self.assertEqual(audit[0]["decision"], "revoked")
        self.assertEqual(audit[0]["reason_code"], "AGENT_TOKEN_REVOKED")
        with self.assertRaises(AgentAuthenticationError):
            self.store.authenticate("Bearer " + issued["token"])

    def test_agent_wide_revocation(self):
        first = self.store.issue_token("opencode", ["runtime.read"])
        second = self.store.issue_token("opencode", ["request.read"])
        self.assertEqual(self.store.revoke_agent("opencode"), 2)
        for item in (first, second):
            with self.assertRaises(AgentAuthenticationError):
                self.store.authenticate("Bearer " + item["token"])

    def test_unknown_scopes_and_invalid_agent_ids_are_rejected(self):
        with self.assertRaises(AgentSecurityError):
            self.store.issue_token("antigravity", ["shell.root"])
        with self.assertRaises(AgentSecurityError):
            self.store.issue_token("../other", ["runtime.read"])

    def test_fine_grained_rfs_and_artifact_scopes_are_registered(self):
        scopes = [
            "fs.roots.read",
            "fs.read",
            "fs.write",
            "fs.move",
            "fs.delete",
            "fs.delete_recursive",
            "artifact.upload",
            "artifact.download",
            "artifact.cancel",
        ]
        issued = self.store.issue_token("rfs-agent", scopes)
        principal = self.store.authenticate("Bearer " + issued["token"])
        self.assertEqual(set(principal.scopes), set(scopes))
        for scope in scopes:
            with self.subTest(scope=scope):
                self.assertTrue(principal.allows(scope))

    def test_legacy_filesystem_scopes_do_not_grant_new_rfs_scopes(self):
        legacy = AgentPrincipal(
            agent_id="legacy-agent",
            token_id="legacy-token",
            scopes=("filesystem.read", "filesystem.write"),
        )
        for scope in (
            "fs.roots.read",
            "fs.read",
            "fs.write",
            "fs.move",
            "fs.delete",
            "fs.delete_recursive",
            "artifact.upload",
            "artifact.download",
            "artifact.cancel",
        ):
            with self.subTest(scope=scope):
                self.assertFalse(legacy.allows(scope))

    def test_rfs_request_contract_binds_owner_operation_and_payload(self):
        request_id = "913c8b98-dcdf-48d7-9b68-2d17aebd688a"
        digest = hashlib.sha256(b'{"root_id":"workspace"}').hexdigest()

        self.assertTrue(
            self.store.bind_rfs_request_contract(
                request_id, "rfs-agent", "roots_list", digest
            )
        )
        self.assertFalse(
            self.store.bind_rfs_request_contract(
                request_id, "rfs-agent", "roots_list", digest
            )
        )
        self.assertTrue(self.store.owns_request(request_id, "rfs-agent"))

        with self.assertRaisesRegex(AgentSecurityError, "REQUEST_ID_CONFLICT"):
            self.store.bind_rfs_request_contract(
                request_id,
                "rfs-agent",
                "stat",
                digest,
            )
        different_digest = hashlib.sha256(b'{"root_id":"other"}').hexdigest()
        with self.assertRaisesRegex(AgentSecurityError, "REQUEST_ID_CONFLICT"):
            self.store.bind_rfs_request_contract(
                request_id,
                "rfs-agent",
                "roots_list",
                different_digest,
            )
        with self.assertRaises(AgentAuthorizationError):
            self.store.bind_rfs_request_contract(
                request_id, "other-agent", "roots_list", digest
            )

    def test_rfs_contract_fails_closed_when_request_uuid_has_legacy_owner(self):
        request_id = "1c087bba-7022-48c5-a52a-3a9d5bcff005"
        self.store.bind_request_owner(request_id, "existing-agent")
        digest = hashlib.sha256(b"{}").hexdigest()
        with self.assertRaisesRegex(AgentSecurityError, "REQUEST_ID_CONFLICT"):
            self.store.bind_rfs_request_contract(
                request_id, "existing-agent", "roots_list", digest
            )

    def test_request_status_is_scoped_to_owning_agent(self):
        a = self.store.issue_token("antigravity", ["request.read"])
        b = self.store.issue_token("opencode", ["request.read"])
        principal_a = self.store.authenticate("Bearer " + a["token"])
        principal_b = self.store.authenticate("Bearer " + b["token"])
        request_id = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        self.store.bind_request_owner(request_id, "antigravity")
        self.assertTrue(self.store.can_read_request(request_id, principal_a))
        self.assertFalse(self.store.can_read_request(request_id, principal_b))

    def test_request_read_any_does_not_override_exact_owner_check(self):
        owner_token = self.store.issue_token("owner-agent", ["request.read"])
        broad_reader_token = self.store.issue_token(
            "broad-reader", ["request.read:any"]
        )
        broad_reader = self.store.authenticate("Bearer " + broad_reader_token["token"])
        request_id = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        self.store.bind_request_owner(request_id, "owner-agent")

        self.assertTrue(self.store.can_read_request(request_id, broad_reader))
        self.assertFalse(self.store.owns_request(request_id, broad_reader.agent_id))
        self.assertTrue(self.store.owns_request(request_id, "owner-agent"))

    def test_release_request_owner_only_removes_matching_agent_binding(self):
        request_id = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        issued = self.store.issue_token("antigravity", ["request.read"])
        principal = self.store.authenticate("Bearer " + issued["token"])
        self.store.bind_request_owner(request_id, "antigravity")

        self.assertFalse(self.store.release_request_owner(request_id, "opencode"))
        self.assertTrue(self.store.can_read_request(request_id, principal))
        self.assertTrue(self.store.release_request_owner(request_id, "antigravity"))
        self.assertFalse(self.store.can_read_request(request_id, principal))
        self.assertFalse(self.store.release_request_owner(request_id, "antigravity"))

    def test_request_read_any_scope_is_explicit(self):
        issued = self.store.issue_token("audit-admin", ["request.read:any"])
        principal = self.store.authenticate("Bearer " + issued["token"])
        self.assertTrue(
            self.store.can_read_request(
                "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31", principal
            )
        )

    def test_audit_never_requires_or_stores_plaintext_token(self):
        self.store.audit_request(
            agent_id="opencode",
            token_id="token-key",
            method="GET",
            path="/api/v1/runtime/capabilities",
            decision="allowed",
            http_status=200,
            duration_ms=3,
        )
        records = self.store.list_audit(agent_id="opencode")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["decision"], "allowed")
        self.assertNotIn("token", records[0])
        self.assertNotIn("script", records[0])


    def test_sliding_window_rate_limit_is_per_agent_and_action(self):
        self.assertEqual(
            self.store.consume_rate_limit("antigravity", "read", limit=2),
            0,
        )
        self.assertEqual(
            self.store.consume_rate_limit("antigravity", "read", limit=2),
            0,
        )
        self.assertGreater(
            self.store.consume_rate_limit("antigravity", "read", limit=2),
            0,
        )
        # Another Agent and another action have independent windows.
        self.assertEqual(
            self.store.consume_rate_limit("opencode", "read", limit=2),
            0,
        )
        self.assertEqual(
            self.store.consume_rate_limit("antigravity", "status", limit=1),
            0,
        )

    def test_per_agent_inflight_execution_limit(self):
        first = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        second = "a20f8b2c-6d01-4f9b-9c18-53ddf5dcae32"
        third = "b20f8b2c-6d01-4f9b-9c18-53ddf5dcae33"
        self.assertTrue(
            self.store.begin_execution("antigravity", first, max_inflight=1)
        )
        self.assertFalse(
            self.store.begin_execution("antigravity", second, max_inflight=1)
        )
        self.assertEqual(self.store.active_execution_count("antigravity"), 1)
        # A different Agent has an independent slot and a distinct request ID.
        self.assertTrue(
            self.store.begin_execution("opencode", second, max_inflight=1)
        )
        self.store.end_execution("antigravity", first)
        self.assertTrue(
            self.store.begin_execution("antigravity", third, max_inflight=1)
        )
        self.assertEqual(self.store.active_execution_count("antigravity"), 1)

    def test_active_execution_reservation_survives_store_reopen(self):
        first = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        second = "a20f8b2c-6d01-4f9b-9c18-53ddf5dcae32"
        db_path = self.store.db_path
        self.assertTrue(self.store.begin_execution("antigravity", first))
        self.store.close()
        reopened = AgentSecurityStore(db_path)
        try:
            self.assertEqual(reopened.active_execution_count("antigravity"), 1)
            self.assertFalse(
                reopened.begin_execution("antigravity", second, max_inflight=1)
            )
            reopened.end_execution("antigravity", first)
            self.assertTrue(
                reopened.begin_execution("antigravity", second, max_inflight=1)
            )
        finally:
            reopened.close()
        # Prevent tearDown from closing an already closed connection.
        self.store = AgentSecurityStore(db_path)

    def test_request_owner_is_permanent_and_cannot_be_reassigned(self):
        request_id = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        owner = self.store.issue_token("antigravity", ["request.read"])
        other = self.store.issue_token("opencode", ["request.read"])
        principal = self.store.authenticate("Bearer " + owner["token"])
        other_principal = self.store.authenticate("Bearer " + other["token"])
        self.store.bind_request_owner(request_id, "antigravity")
        self.assertTrue(self.store.can_read_request(request_id, principal))

        # Simulate an owner record older than every current runtime retention.
        self.store._conn.execute(
            "UPDATE agent_request_owners SET created_at = ? WHERE request_id = ?",
            (0, request_id),
        )
        self.assertTrue(self.store.can_read_request(request_id, principal))
        self.assertFalse(self.store.can_read_request(request_id, other_principal))
        with self.assertRaisesRegex(AgentSecurityError, "already has an owner"):
            self.store.bind_request_owner(request_id, "opencode")
        row = self.store._conn.execute(
            "SELECT agent_id, created_at FROM agent_request_owners WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        self.assertEqual(row["agent_id"], "antigravity")
        self.assertEqual(row["created_at"], 0)

        # Ownership is persisted across Host-A security-store restarts.
        db_path = self.store.db_path
        self.store.close()
        self.store = AgentSecurityStore(db_path)
        self.assertTrue(self.store.can_read_request(request_id, principal))
        with self.assertRaisesRegex(AgentSecurityError, "already has an owner"):
            self.store.bind_request_owner(request_id, "opencode")

    def test_persistent_execution_reservation_survives_store_reopen(self):
        first = "d20f8b2c-6d01-4f9b-9c18-53ddf5dcae31"
        second = "a20f8b2c-6d01-4f9b-9c18-53ddf5dcae32"
        db_path = self.store.db_path
        self.assertTrue(self.store.begin_execution("antigravity", first))
        self.store.close()
        self.store = AgentSecurityStore(db_path)
        self.assertEqual(self.store.active_execution_count("antigravity"), 1)
        self.assertFalse(
            self.store.begin_execution("antigravity", second, max_inflight=1)
        )
        self.store.end_execution("antigravity", first)
        self.assertTrue(
            self.store.begin_execution("antigravity", second, max_inflight=1)
        )

    def test_audit_retention_and_max_record_pruning(self):
        for index in range(4):
            self.store.audit_request(
                agent_id="opencode",
                token_id="token-key",
                method="GET",
                path=f"/api/v1/test/{index}",
                decision="allowed",
                http_status=200,
            )
        self.store._conn.execute(
            "UPDATE agent_audit SET timestamp = '2000-01-01T00:00:00.000Z' "
            "WHERE audit_id = 1"
        )
        removed = self.store.prune_audit(retention_days=90, max_records=2)
        self.assertGreaterEqual(removed, 2)
        self.assertLessEqual(len(self.store.list_audit(limit=10)), 2)

if __name__ == "__main__":
    unittest.main()
