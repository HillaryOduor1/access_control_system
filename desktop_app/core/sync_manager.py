# core/sync_manager.py
"""
Sync manager with conflict resolution and exponential backoff.

This revision fixes two bugs that silently dropped offline data:

1. Payload shape mismatch
   The previous version sent {"operation", "collection", "doc_id",
   "data"} as a single op — the backend expects a batch of
   {"op": ...} entries and returned 422 for every request.

2. Offline-created records could never be updated or deleted
   A record created offline had a local integer id (e.g. 5).
   The UPDATE/DELETE that followed used doc_id="5", which the
   server rejected with InvalidId. Now:

   - The client stores the server ObjectId returned by a successful
     CREATE in the local row's `server_id` column.
   - UPDATE / DELETE ops look up that server_id at sync time.
   - Visitors whose host_id points at an offline-created employee
     wait until the employee CREATE has synced before proceeding.

   Operations are sent one per HTTP request so the client can process
   server_id assignments between them within a single sync tick.
"""
from PySide6.QtCore import QThread, Signal, QTimer, QObject
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime
import time
import json

logger = logging.getLogger(__name__)


class SyncManager(QThread):
    """
    Enterprise sync manager with:
    - Automatic sync scheduling
    - Exponential backoff on failure
    - Conflict resolution
    - Non-blocking operations
    """

    sync_completed = Signal(bool, int)   # success, count
    sync_started = Signal()
    sync_progress = Signal(int, int)     # current, total

    def __init__(self, api_client, db_manager, interval_sec: int = 120):
        super().__init__()
        self.api = api_client
        self.db = db_manager
        self.interval = interval_sec
        self.running = True
        self._paused = False
        self._timer: Optional[QTimer] = None
        self._is_syncing = False
        self._sync_count = 0
        self._last_sync_time: Optional[datetime] = None
        self._backoff_seconds = 0
        self._max_backoff = 300  # 5 minutes max

        self.conflict_resolution = "server_wins"  # or "client_wins", "manual"

        logger.info(f"SyncManager initialized with interval: {interval_sec}s")

    # ------------------------------------------------------------------
    # Thread loop
    # ------------------------------------------------------------------

    def run(self):
        self._timer = QTimer()
        self._timer.setParent(self)
        self._timer.timeout.connect(self._do_sync)
        self._timer.setInterval(self.interval * 1000)
        self._timer.start()

        logger.debug("SyncManager thread started")
        self.exec()
        logger.debug("SyncManager thread stopped")

    def _do_sync(self):
        if self._is_syncing or self._paused or not self.running:
            return

        if self._backoff_seconds > 0:
            logger.debug(f"Sync backoff: waiting {self._backoff_seconds}s")
            return

        self._is_syncing = True
        self.sync_started.emit()

        try:
            if self.api.is_online_cached():
                pending = self.db.get_pending_operations()

                if not pending:
                    logger.debug("No pending operations to sync")
                    self.sync_completed.emit(True, 0)
                    self._is_syncing = False
                    self._backoff_seconds = 0
                    return

                self.sync_progress.emit(0, len(pending))
                logger.info(f"Syncing {len(pending)} pending operations")

                success, synced_count = self._sync_operations(pending)

                if success:
                    self.sync_completed.emit(True, synced_count)
                    self._sync_count += synced_count
                    self._last_sync_time = datetime.now()
                    self._backoff_seconds = 0
                    logger.info(
                        f"Sync completed: {synced_count} operations synced"
                    )
                else:
                    self.sync_completed.emit(False, 0)
                    self._apply_backoff()
            else:
                logger.debug("Skipping sync: offline")
                self.sync_completed.emit(False, 0)

        except Exception as e:
            logger.error(f"Sync error: {e}")
            self.sync_completed.emit(False, 0)
            self._apply_backoff()

        self._is_syncing = False

    # ------------------------------------------------------------------
    # Core sync
    # ------------------------------------------------------------------

    def _sync_operations(self, pending: List[Dict]) -> tuple:
        """
        Sync pending operations ONE AT A TIME so intra-batch
        dependencies (visitor.host_id -> employee ObjectId) resolve
        correctly within a single tick.

        Returns (success, synced_count). success is True if the batch
        was processed at the HTTP level, even when individual ops
        failed — failed ops stay queued and retry next tick.
        """
        if not pending:
            return True, 0

        synced_ids: List[int] = []
        failed_ids: List[int] = []
        synced_count = 0

        for op in pending:
            try:
                # 1. Resolve the doc_id to send to the server.
                doc_id = self._resolve_doc_id(op)
                if doc_id is False:
                    # The local row's CREATE has not synced yet. Leave
                    # this op in the queue, retry next tick.
                    failed_ids.append(op["id"])
                    logger.debug(
                        f"Sync op {op['id']} deferred: server_id not assigned"
                    )
                    continue

                # 2. Resolve foreign-key references inside data.
                data, ready = self._resolve_references(
                    op["collection"], op["data"]
                )
                if not ready:
                    failed_ids.append(op["id"])
                    logger.debug(
                        f"Sync op {op['id']} deferred: reference target "
                        f"not synced yet"
                    )
                    continue

                payload = {
                    "operations": [{
                        "op": op["operation"],
                        "collection": op["collection"],
                        "doc_id": doc_id,
                        "data": data,
                    }]
                }

                # 3. Send. Auth errors abort the loop; everything else
                #    just fails this op.
                try:
                    result = self.api.request(
                        "POST", "/sync", json=payload, timeout=60.0
                    )
                except Exception as e:
                    logger.error(
                        f"Sync request failed for op {op['id']}: {e}"
                    )
                    failed_ids.append(op["id"])
                    if "401" in str(e) or "403" in str(e):
                        break
                    continue

                if not result or not result.get("success"):
                    failed_ids.append(op["id"])
                    continue

                per_op = result.get("results") or []
                op_result = per_op[0] if per_op else {"status": "error"}

                if op_result.get("status") == "ok":
                    synced_ids.append(op["id"])
                    synced_count += 1
                    self.sync_progress.emit(synced_count, len(pending))

                    # 4. For CREATE, persist the server ObjectId so
                    #    subsequent UPDATE / DELETE ops can target it.
                    if (op["operation"] == "CREATE"
                            and op_result.get("id")):
                        try:
                            self.db.set_server_id(
                                op["collection"],
                                op["doc_id"],
                                op_result["id"],
                            )
                            logger.debug(
                                f"Stored server_id {op_result['id']} for "
                                f"{op['collection']}/{op['doc_id']}"
                            )
                        except Exception as e:
                            logger.warning(
                                f"Failed to save server_id: {e}"
                            )
                else:
                    failed_ids.append(op["id"])
                    logger.warning(
                        f"Sync op {op['id']} ({op['operation']} "
                        f"{op['collection']}) failed: "
                        f"{op_result.get('reason', 'unknown')}"
                    )

            except Exception as e:
                logger.error(
                    f"Unexpected error syncing op {op['id']}: {e}",
                    exc_info=True,
                )
                failed_ids.append(op["id"])

        if synced_ids:
            self.db.mark_synced(synced_ids)
        if failed_ids:
            self.db.increment_sync_attempts(failed_ids)

        return True, synced_count

    def _resolve_doc_id(self, op: Dict):
        """
        Determine the correct doc_id for this op.

        CREATE  -> local integer id (as string). The server assigns
                   the ObjectId and returns it; we store it next.
        UPDATE / DELETE -> server ObjectId, looked up via db.get_server_id.
                   Returns False if the row is not synced yet (this op
                   must retry next tick).
        """
        if op["operation"] == "CREATE":
            return str(op["doc_id"]) if op.get("doc_id") else None

        local_id = op.get("doc_id")
        if not local_id:
            return None

        # Already ObjectId-shaped? Use as-is.
        s = str(local_id)
        if len(s) == 24 and all(c in "0123456789abcdefABCDEF" for c in s):
            return s

        server_id = self.db.get_server_id(op["collection"], local_id)
        if server_id:
            return server_id

        # CREATE for this row hasn't synced yet.
        return False

    def _resolve_references(self, collection: str, data: Dict) -> tuple:
        """
        Replace local integer foreign keys in `data` with server ObjectIds.

        Currently resolves:
            visitors.host_id -> employees.server_id

        Returns (data, ready). ready=False means a required reference
        target hasn't synced yet and the op should be deferred.
        """
        if not isinstance(data, dict):
            return data, True

        data = dict(data)

        if collection == "visitors":
            host_id = data.get("host_id")
            if host_id:
                s = str(host_id)
                # Already an ObjectId?
                if len(s) == 24 and all(
                    c in "0123456789abcdefABCDEF" for c in s
                ):
                    pass
                else:
                    server_id = self.db.get_server_id("employees", host_id)
                    if server_id:
                        data["host_id"] = server_id
                    else:
                        # Employee CREATE hasn't synced — defer.
                        return data, False

        return data, True

    # ------------------------------------------------------------------
    # Conflict resolution (server-authoritative by default)
    # ------------------------------------------------------------------

    def _resolve_conflict(self, operation: Dict, conflict: Dict) -> bool:
        if self.conflict_resolution == "server_wins":
            return True

        if self.conflict_resolution == "client_wins":
            try:
                payload = {
                    "operations": [{
                        "op": operation["operation"],
                        "collection": operation["collection"],
                        "doc_id": operation["doc_id"],
                        "data": operation["data"],
                        "force": True,
                    }]
                }
                result = self.api.request("POST", "/sync", json=payload)
                return bool(result.get("success", False))
            except Exception:
                return False

        if self.conflict_resolution == "manual":
            logger.warning(
                f"Manual conflict resolution required for op {operation['id']}"
            )
            return False

        return False

    # ------------------------------------------------------------------
    # Backoff
    # ------------------------------------------------------------------

    def _apply_backoff(self):
        if self._backoff_seconds == 0:
            self._backoff_seconds = 30
        else:
            self._backoff_seconds = min(
                self._backoff_seconds * 2, self._max_backoff
            )

        if self._timer:
            self._timer.setInterval(self._backoff_seconds * 1000)
            logger.debug(
                f"Sync backoff applied: {self._backoff_seconds}s"
            )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def stop(self):
        self.running = False
        self._paused = True

        if self._timer:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer.deleteLater()
            self._timer = None

        self.quit()
        if not self.wait(2000):
            logger.warning(
                "SyncManager thread did not exit within 2s; "
                "continuing shutdown without terminate()."
            )
        logger.info("SyncManager stopped")

    def pause(self):
        self._paused = True
        logger.debug("SyncManager paused")

    def resume(self):
        self._paused = False
        self._backoff_seconds = 0
        if self._timer:
            self._timer.setInterval(self.interval * 1000)
        logger.debug("SyncManager resumed")

    def sync(self):
        if self.running and not self._paused and not self._is_syncing:
            QTimer.singleShot(0, self._do_sync)
            logger.debug("Manual sync triggered")
        else:
            logger.debug("Manual sync skipped (not ready)")

    def sync_now(self):
        if self.running and not self._is_syncing:
            self._do_sync()

    def get_status(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "paused": self._paused,
            "is_syncing": self._is_syncing,
            "last_sync": (
                self._last_sync_time.isoformat()
                if self._last_sync_time else None
            ),
            "sync_count": self._sync_count,
            "backoff_seconds": self._backoff_seconds,
            "pending_operations": len(self.db.get_pending_operations()),
        }

'''# core/sync_manager.py
"""
sync manager with conflict resolution and exponential backoff.
"""
from PySide6.QtCore import QThread, Signal, QTimer, QObject
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime
import time
import json

logger = logging.getLogger(__name__)


class SyncManager(QThread):
    """
    Enterprise sync manager with:
    - Automatic sync scheduling
    - Exponential backoff on failure
    - Conflict resolution
    - Non-blocking operations
    """

    sync_completed = Signal(bool, int)  # success, count
    sync_started = Signal()
    sync_progress = Signal(int, int)  # current, total

    def __init__(self, api_client, db_manager, interval_sec: int = 120):
        super().__init__()
        self.api = api_client
        self.db = db_manager
        self.interval = interval_sec
        self.running = True
        self._paused = False
        self._timer: Optional[QTimer] = None
        self._is_syncing = False
        self._sync_count = 0
        self._last_sync_time: Optional[datetime] = None
        self._backoff_seconds = 0
        self._max_backoff = 300  # 5 minutes max

        # Conflict resolution strategy
        self.conflict_resolution = "server_wins"  # or "client_wins", "manual"

        logger.info(f"SyncManager initialized with interval: {interval_sec}s")

    def run(self):
        """Main thread loop - uses QTimer for event-driven sync."""
        # Create timer with `self` as parent so it is deleted with the
        # thread object rather than leaking or being garbage-collected
        # out from under the event loop.
        self._timer = QTimer()
        self._timer.setParent(self)
        self._timer.timeout.connect(self._do_sync)
        self._timer.setInterval(self.interval * 1000)
        self._timer.start()

        logger.debug("SyncManager thread started")

        # Keep the thread event loop running
        self.exec()

        logger.debug("SyncManager thread stopped")

    def _do_sync(self):
        """Perform sync operation - called by timer."""
        if self._is_syncing or self._paused or not self.running:
            return

        # Check if backoff is active
        if self._backoff_seconds > 0:
            # Wait before retrying
            logger.debug(f"Sync backoff: waiting {self._backoff_seconds}s")
            return

        self._is_syncing = True
        self.sync_started.emit()

        try:
            if self.api.is_online_cached():
                pending = self.db.get_pending_operations()

                if not pending:
                    logger.debug("No pending operations to sync")
                    self.sync_completed.emit(True, 0)
                    self._is_syncing = False
                    # Reset backoff on success
                    self._backoff_seconds = 0
                    return

                self.sync_progress.emit(0, len(pending))
                logger.info(f"Syncing {len(pending)} pending operations")

                success, synced_count = self._sync_operations(pending)

                if success:
                    self.sync_completed.emit(True, synced_count)
                    self._sync_count += synced_count
                    self._last_sync_time = datetime.now()
                    # Reset backoff on success
                    self._backoff_seconds = 0
                    logger.info(f"Sync completed: {synced_count} operations synced")
                else:
                    self.sync_completed.emit(False, 0)
                    # Apply exponential backoff
                    self._apply_backoff()

            else:
                logger.debug("Skipping sync: offline")
                self.sync_completed.emit(False, 0)

        except Exception as e:
            logger.error(f"Sync error: {e}")
            self.sync_completed.emit(False, 0)
            self._apply_backoff()

        self._is_syncing = False

    ''def _sync_operations(self, pending: List[Dict]) -> tuple:
        """
        Sync pending operations with conflict resolution.

        Returns:
            (success, synced_count)
        """
        synced_ids = []
        failed_ids = []
        synced_count = 0

        for op in pending:
            try:
                # Prepare payload
                payload = {
                    "operation": op["operation"],
                    "collection": op["collection"],
                    "doc_id": op["doc_id"],
                    "data": op["data"]
                }

                # Send to server
                result = self.api.request("POST", "/sync", json=payload)

                if result.get("success"):
                    synced_ids.append(op["id"])
                    synced_count += 1
                    self.sync_progress.emit(synced_count, len(pending))
                else:
                    # Handle conflict
                    conflict = result.get("conflict")
                    if conflict:
                        resolved = self._resolve_conflict(op, conflict)
                        if resolved:
                            synced_ids.append(op["id"])
                            synced_count += 1
                        else:
                            failed_ids.append(op["id"])
                            logger.warning(f"Conflict unresolved for operation {op['id']}")
                    else:
                        failed_ids.append(op["id"])
                        logger.warning(f"Sync failed for operation {op['id']}: {result.get('error', 'Unknown error')}")

            except Exception as e:
                logger.error(f"Error syncing operation {op['id']}: {e}")
                failed_ids.append(op["id"])
                # Don't continue on critical errors
                if "401" in str(e) or "403" in str(e):
                    # Authentication error - stop syncing
                    return False, 0

        # Mark successful operations as synced
        if synced_ids:
            self.db.mark_synced(synced_ids)

        # Increment attempt count for failed operations
        if failed_ids:
            self.db.increment_sync_attempts(failed_ids)

        return True, synced_count''
    def _sync_operations(self, pending: List[Dict]) -> tuple:
        """
        Sync pending operations as a single batch.

        Contract (matches backend/app/routes/sync.py):
          Request : {"operations": [{"op", "collection", "doc_id", "data"}, ...]}
          Response: {"success": bool, "results": [{"status": "ok"|"error", ...}]}
        """
        if not pending:
            return True, 0

        operations = []
        for op in pending:
            operations.append({
                "op": op["operation"],           # <-- "op", not "operation"
                "collection": op["collection"],
                "doc_id": str(op["doc_id"]) if op.get("doc_id") else None,
                "data": op["data"],
            })

        try:
            result = self.api.request(
                "POST", "/sync",
                json={"operations": operations},
                timeout=60.0,
            )
        except Exception as e:
            logger.error(f"Sync batch request failed: {e}")
            self.db.increment_sync_attempts([op["id"] for op in pending])
            return False, 0

        if not result or not result.get("success"):
            logger.warning(
                f"Sync batch rejected: {result!r}"
            )
            self.db.increment_sync_attempts([op["id"] for op in pending])
            return False, 0

        per_op = result.get("results") or []
        synced_ids: List[int] = []
        failed_ids: List[int] = []

        # zip() is safe here: the backend returns one result per operation
        # in order. If the lengths differ (server bug), the missing tail
        # is treated as failed.
        for idx, op in enumerate(pending):
            op_result = per_op[idx] if idx < len(per_op) else {"status": "error"}
            if (op_result or {}).get("status") == "ok":
                synced_ids.append(op["id"])
                self.sync_progress.emit(len(synced_ids), len(pending))
            else:
                failed_ids.append(op["id"])
                logger.warning(
                    f"Sync op {op['id']} ({op['operation']} "
                    f"{op['collection']}) failed: "
                    f"{(op_result or {}).get('reason', 'unknown')}"
                )

        if synced_ids:
            self.db.mark_synced(synced_ids)
        if failed_ids:
            self.db.increment_sync_attempts(failed_ids)

        # Return True even if some ops failed: the batch succeeded at the
        # HTTP level, so we shouldn't trigger the outer backoff. Failed
        # ops stay in the queue and retry on the next tick.
        return True, len(synced_ids)

    def _resolve_conflict(self, operation: Dict, conflict: Dict) -> bool:
        """
        Resolve sync conflict based on strategy.

        Returns:
            True if resolved, False if needs manual intervention
        """
        if self.conflict_resolution == "server_wins":
            # Server version is authoritative
            return True

        elif self.conflict_resolution == "client_wins":
            # Client version is authoritative
            # Re-send with force flag
            try:
                payload = {
                    "operation": operation["operation"],
                    "collection": operation["collection"],
                    "doc_id": operation["doc_id"],
                    "data": operation["data"],
                    "force": True
                }
                result = self.api.request("POST", "/sync", json=payload)
                return result.get("success", False)
            except Exception:
                return False

        elif self.conflict_resolution == "manual":
            # Manual resolution - log and skip
            logger.warning(f"Manual conflict resolution required for operation {operation['id']}")
            return False

        return False

    def _apply_backoff(self):
        """Apply exponential backoff for retries."""
        if self._backoff_seconds == 0:
            self._backoff_seconds = 30  # Start with 30 seconds
        else:
            self._backoff_seconds = min(self._backoff_seconds * 2, self._max_backoff)

        # Schedule next sync attempt after backoff
        if self._timer:
            self._timer.setInterval(self._backoff_seconds * 1000)
            logger.debug(f"Sync backoff applied: {self._backoff_seconds}s")

    def stop(self):
        """Stop the sync manager - non-blocking."""
        self.running = False
        self._paused = True

        # Stop timer
        if self._timer:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer.deleteLater()
            self._timer = None

        # Quit the thread event loop
        self.quit()

        # Wait for thread to finish (with timeout). If it doesn't stop
        # in time, log a warning and continue — do NOT call terminate()
        # because that can leave locks held and corrupt the DB.
        if not self.wait(2000):
            logger.warning(
                "SyncManager thread did not exit within 2s; "
                "continuing shutdown without terminate()."
            )

        logger.info("SyncManager stopped")

    def pause(self):
        """Pause sync operations."""
        self._paused = True
        logger.debug("SyncManager paused")

    def resume(self):
        """Resume sync operations."""
        self._paused = False
        self._backoff_seconds = 0  # Reset backoff on resume

        # Reset timer to normal interval
        if self._timer:
            self._timer.setInterval(self.interval * 1000)

        logger.debug("SyncManager resumed")

    def sync(self):
        """Manual sync trigger - immediate sync."""
        if self.running and not self._paused and not self._is_syncing:
            # Schedule sync immediately
            QTimer.singleShot(0, self._do_sync)
            logger.debug("Manual sync triggered")
        else:
            logger.debug("Manual sync skipped (not ready)")

    def sync_now(self):
        """Force sync immediately (blocking)."""
        if self.running and not self._is_syncing:
            self._do_sync()

    def get_status(self) -> Dict[str, Any]:
        """Get sync status."""
        return {
            "running": self.running,
            "paused": self._paused,
            "is_syncing": self._is_syncing,
            "last_sync": self._last_sync_time.isoformat() if self._last_sync_time else None,
            "sync_count": self._sync_count,
            "backoff_seconds": self._backoff_seconds,
            "pending_operations": len(self.db.get_pending_operations())
        }'''

