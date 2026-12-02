# request_broker.py
# -*- coding: utf-8 -*-
"""Durable B-side request admission and deduplication.

The broker is intentionally runtime-agnostic. It hashes opaque request
payloads, atomically claims request IDs, executes a supplied callback once,
and caches bounded results. It does not create Sessions or interpret Tcl,
SKILL, Capture, Allegro, or Shell commands.
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from request_tracker import RequestTrackerError, encode_bounded_json_payload


class RequestBrokerError(ValueError):
    """Raised when a broker request or persisted result is invalid."""


class RequestBroker:
    DEFAULT_TTL_SECONDS = 24 * 60 * 60
    DEFAULT_MAX_RECORDS = 10000
    MAX_RESULT_BYTES = 64000

    def __init__(
        self,
        db_path: Optional[str] = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_records: int = DEFAULT_MAX_RECORDS,
        running_stale_seconds: float = 120.0,
        heartbeat_interval_seconds: float = 30.0,
    ):
        self.db_path = str(db_path or self.default_db_path())
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_records = max(1, int(max_records))
        self.running_stale_seconds = max(0.1, float(running_stale_seconds))
        self.heartbeat_interval_seconds = max(0.05, float(heartbeat_interval_seconds))
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._closed = False
        self._shutdown_started = False
        self._active_execute = 0
        self._heartbeat_threads = set()

        parent = Path(self.db_path).expanduser().resolve().parent
        parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=15.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 15000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
        self._initialize_schema()
        self._recover_stale_requests()

    @staticmethod
    def default_db_path() -> str:
        configured = os.environ.get("AIRBRIDGE_RUNTIME_DB", "").strip()
        if configured:
            return configured
        if os.name == "nt":
            root = os.environ.get("LOCALAPPDATA") or str(Path.home())
            return str(Path(root) / "AirBridge" / "runtime_broker.sqlite3")
        root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        return str(Path(root) / "airbridge" / "runtime_broker.sqlite3")

    @staticmethod
    def validate_request_id(request_id: Any) -> str:
        if not isinstance(request_id, str):
            raise RequestBrokerError("request_id must be a UUID string")
        try:
            return str(uuid.UUID(request_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise RequestBrokerError("request_id must be a valid UUID") from exc

    @staticmethod
    def payload_digest(payload: Dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise RequestBrokerError("request payload must be a JSON object")
        try:
            canonical = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise RequestBrokerError(f"request payload is not canonical JSON: {exc}") from exc
        return hashlib.sha256(canonical).hexdigest()

    @classmethod
    def _bounded_result(cls, result: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(result, dict):
            raise RequestBrokerError("executor must return a JSON object")
        try:
            encoded = encode_bounded_json_payload(result, cls.MAX_RESULT_BYTES)
            bounded = json.loads(encoded.decode("utf-8"))
        except (RequestTrackerError, json.JSONDecodeError) as exc:
            raise RequestBrokerError(f"executor result cannot be stored safely: {exc}") from exc
        return bounded

    def _initialize_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS broker_requests (
                    request_id TEXT PRIMARY KEY,
                    request_kind TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    result_json TEXT,
                    error TEXT
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_broker_requests_updated "
                "ON broker_requests(state, updated_at)"
            )

    def _mark_stale_running_locked(self, now: float) -> int:
        cutoff = now - self.running_stale_seconds
        result = {
            "request_state": "unknown",
            "error": {
                "code": "BROKER_HEARTBEAT_TIMEOUT",
                "message": (
                    "No broker heartbeat was received before the stale-request "
                    "deadline; remote execution outcome cannot be confirmed"
                ),
            },
        }
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        cursor = self._conn.execute(
            """
            UPDATE broker_requests
            SET state = 'unknown', result_json = ?, error = ?, updated_at = ?
            WHERE state = 'running' AND updated_at <= ?
            """,
            (encoded, result["error"]["message"], now, cutoff),
        )
        return cursor.rowcount

    def _recover_stale_requests(self, now: Optional[float] = None) -> int:
        """Convert RUNNING records without a recent broker heartbeat to UNKNOWN.

        A second AirBridge process must not mark a live request as interrupted.
        The executing broker refreshes updated_at periodically. Only a record
        that has missed the heartbeat deadline is considered indeterminate.
        UNKNOWN is non-retryable with the same ID, avoiding duplicate side effects.
        """
        current_time = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                count = self._mark_stale_running_locked(current_time)
                self._conn.execute("COMMIT")
                return count
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _heartbeat_request(
        self, request_id: str, stop_event: threading.Event
    ) -> None:
        try:
            while not stop_event.wait(self.heartbeat_interval_seconds):
                with self._lock:
                    if self._closed:
                        return
                    self._conn.execute(
                        """
                        UPDATE broker_requests
                        SET updated_at = ?
                        WHERE request_id = ? AND state = 'running'
                        """,
                        (time.time(), request_id),
                    )
        finally:
            with self._condition:
                self._heartbeat_threads.discard(threading.current_thread())
                self._condition.notify_all()

    def _prune_locked(self, now: float, reserve_slot: bool = False) -> None:
        self._mark_stale_running_locked(now)
        cutoff = now - self.ttl_seconds
        self._conn.execute(
            """
            DELETE FROM broker_requests
            WHERE state IN ('completed', 'accepted', 'failed', 'unknown')
              AND updated_at <= ?
            """,
            (cutoff,),
        )

        count = int(
            self._conn.execute("SELECT COUNT(*) FROM broker_requests").fetchone()[0]
        )
        overflow = count - self.max_records + (1 if reserve_slot else 0)
        if overflow > 0:
            self._conn.execute(
                """
                DELETE FROM broker_requests
                WHERE request_id IN (
                    SELECT request_id
                    FROM broker_requests
                    WHERE state IN ('completed', 'accepted', 'failed', 'unknown')
                    ORDER BY updated_at ASC, rowid ASC
                    LIMIT ?
                )
                """,
                (overflow,),
            )

    def execute(
        self,
        request_id: str,
        request_kind: str,
        payload: Dict[str, Any],
        executor: Callable[[], Dict[str, Any]],
    ) -> Dict[str, Any]:
        # Admission and active-call registration are atomic with begin_shutdown().
        with self._condition:
            if self._closed:
                raise RequestBrokerError("request broker is closed")
            if self._shutdown_started:
                raise RequestBrokerError("request broker is shutting down")
            self._active_execute += 1
            self._condition.notify_all()
        try:
            return self._execute_admitted(
                request_id, request_kind, payload, executor
            )
        finally:
            with self._condition:
                self._active_execute -= 1
                self._condition.notify_all()

    def _execute_admitted(
        self,
        request_id: str,
        request_kind: str,
        payload: Dict[str, Any],
        executor: Callable[[], Dict[str, Any]],
    ) -> Dict[str, Any]:
        normalized_id = self.validate_request_id(request_id)
        if not isinstance(request_kind, str) or not request_kind.strip():
            raise RequestBrokerError("request_kind must be a non-empty string")
        if not callable(executor):
            raise RequestBrokerError("executor must be callable")

        digest = self.payload_digest(payload)
        now = time.time()

        with self._lock:
            if self._closed:
                raise RequestBrokerError("request broker is closed")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._prune_locked(now, reserve_slot=False)
                row = self._conn.execute(
                    "SELECT * FROM broker_requests WHERE request_id = ?",
                    (normalized_id,),
                ).fetchone()

                if row is not None:
                    self._conn.execute("COMMIT")
                    if (
                        row["request_kind"] != request_kind.strip()
                        or row["payload_sha256"] != digest
                    ):
                        return {
                            "disposition": "conflict",
                            "state": row["state"],
                            "error": {
                                "code": "REQUEST_ID_CONFLICT",
                                "message": (
                                    "request_id was previously used with a different payload"
                                ),
                            },
                        }
                    if row["state"] == "running":
                        return {
                            "disposition": "in_progress",
                            "state": "running",
                            "result": None,
                        }
                    cached_result = (
                        json.loads(row["result_json"])
                        if row["result_json"]
                        else None
                    )
                    return {
                        "disposition": "cached",
                        "state": row["state"],
                        "result": cached_result,
                    }

                # A new admission may recycle the oldest terminal result, but
                # active RUNNING requests are never evicted.
                self._prune_locked(now, reserve_slot=True)
                count = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM broker_requests"
                    ).fetchone()[0]
                )
                if count >= self.max_records:
                    self._conn.execute("COMMIT")
                    return {
                        "disposition": "capacity_rejected",
                        "state": "rejected",
                        "error": {
                            "code": "BROKER_CAPACITY",
                            "message": (
                                "request broker is full; active requests were not evicted"
                            ),
                        },
                    }

                self._conn.execute(
                    """
                    INSERT INTO broker_requests
                    (request_id, request_kind, payload_sha256, state,
                     created_at, updated_at, result_json, error)
                    VALUES (?, ?, ?, 'running', ?, ?, NULL, NULL)
                    """,
                    (
                        normalized_id,
                        request_kind.strip(),
                        digest,
                        now,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_request,
            args=(normalized_id, heartbeat_stop),
            name=f"AirBridgeRequestHeartbeat-{normalized_id[:8]}",
            daemon=True,
        )
        with self._condition:
            self._heartbeat_threads.add(heartbeat_thread)
            try:
                heartbeat_thread.start()
            except Exception:
                self._heartbeat_threads.discard(heartbeat_thread)
                self._condition.notify_all()
                raise
        try:
            raw_result = executor()
            bounded_result = self._bounded_result(raw_result)
            terminal_state = (
                "unknown"
                if bounded_result.get("request_state") == "unknown"
                else "accepted"
                if bounded_result.get("status") == "running"
                and bounded_result.get("async") is True
                else "failed"
                if bounded_result.get("success") is False or bounded_result.get("error")
                else "completed"
            )
            error_text = None
        except Exception as exc:
            bounded_result = {
                "success": False,
                "error": {
                    "code": "BROKER_EXECUTOR_ERROR",
                    "message": str(exc),
                },
            }
            terminal_state = "failed"
            error_text = str(exc)

        finally:
            heartbeat_stop.set()
            # Do not persist the result or release execute admission before heartbeat exits.
            heartbeat_thread.join()

        result_json = json.dumps(
            bounded_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        completed_at = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE broker_requests
                    SET state = ?, result_json = ?, error = ?, updated_at = ?
                    WHERE request_id = ? AND state = 'running'
                    """,
                    (
                        terminal_state,
                        result_json,
                        error_text,
                        completed_at,
                        normalized_id,
                    ),
                )
                row = self._conn.execute(
                    "SELECT state, result_json FROM broker_requests WHERE request_id = ?",
                    (normalized_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        if row is None:
            return {
                "disposition": "unknown",
                "state": "unknown",
                "result": {
                    "request_state": "unknown",
                    "error": {
                        "code": "BROKER_RECORD_LOST",
                        "message": "request record disappeared before result persistence",
                    },
                },
            }
        persisted_result = json.loads(row["result_json"]) if row["result_json"] else bounded_result
        return {
            "disposition": "executed",
            "state": row["state"],
            "result": persisted_result,
        }

    def get(self, request_id: str) -> Dict[str, Any]:
        normalized_id = self.validate_request_id(request_id)
        with self._lock:
            if self._closed:
                raise RequestBrokerError("request broker is closed")
            self._prune_locked(time.time())
            row = self._conn.execute(
                "SELECT * FROM broker_requests WHERE request_id = ?",
                (normalized_id,),
            ).fetchone()
            if row is None:
                return {"request_id": normalized_id, "state": "not_found"}
            return {
                "request_id": normalized_id,
                "kind": row["request_kind"],
                "state": row["state"],
                "payload_sha256": row["payload_sha256"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "result": json.loads(row["result_json"]) if row["result_json"] else None,
                "error": row["error"],
            }

    def begin_shutdown(self) -> bool:
        """Permanently reject new execute calls; safe to call repeatedly."""
        with self._condition:
            self._shutdown_started = True
            self._condition.notify_all()
            return True

    def wait_for_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait for all admitted execute calls and heartbeat threads to exit.

        Returns False on timeout and leaves the SQLite connection open.
        """
        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + max(0.0, float(timeout))

        with self._condition:
            while self._active_execute or self._heartbeat_threads:
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def close(self, timeout: Optional[float] = None) -> bool:
        """Close SQLite only after admitted work and heartbeat threads are idle.

        A timeout is non-destructive: the broker stays quiesced and the
        connection remains open so a later close() call can retry safely.
        """
        self.begin_shutdown()
        if not self.wait_for_idle(timeout):
            return False

        with self._condition:
            if self._closed:
                return True
            if self._active_execute or self._heartbeat_threads:
                return False
            self._conn.close()
            self._closed = True
            self._condition.notify_all()
            return True
