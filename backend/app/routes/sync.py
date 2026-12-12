# app/routes/sync.py
"""
Batch sync endpoint for the offline-capable desktop client.

Security (this revision)
------------------------
- Collection whitelist: only visitors / employees / access_logs are
  writable. Prevents a compromised client from injecting documents
  into `users`, `password_reset_tokens`, or any future collection.
- Tenant injection: every write is scoped to the caller's tenant_id.
  The client cannot set or override `tenant_id`.
- Field whitelist: only known fields per collection are accepted.
  Server-authoritative fields (`_id`, `created_at`, `updated_at`,
  `tenant_id`, `synced_by`, `password_hash`, `is_active` for
  protected collections, etc.) are injected or preserved by the
  server, never by the client.
- ObjectId validation: UPDATE / DELETE with a malformed doc_id are
  rejected with a clear reason instead of a 500 stack trace.

Behaviour contract (must match core/sync_manager.py)
----------------------------------------------------
Request  : {"operations": [{"op", "collection", "doc_id", "data"}, ...]}
Response : {"success": true,
            "results": [{"status": "ok",   "id": "<new _id>"},   # CREATE
                        {"status": "ok",   "modified": 1},        # UPDATE
                        {"status": "ok",   "deleted": 1},         # DELETE
                        {"status": "error","reason": "..."}]}
"""
from datetime import datetime, timezone
import logging

from fastapi import APIRouter, Depends
from bson import ObjectId
from bson.errors import InvalidId

from ..schemas.sync import SyncBatch, SyncResult
from ..config import db
from .auth import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sync", tags=["Sync"])


# ---------------------------------------------------------------------------
# Whitelists
# ---------------------------------------------------------------------------

ALLOWED_COLLECTIONS = {"visitors", "employees", "access_logs"}

# Fields the CLIENT is allowed to set per collection. Anything not listed
# is silently dropped before the write. Server-authoritative fields
# (tenant_id, created_at, updated_at, synced_by) are added by the server
# below and are NOT listed here, so a malicious client cannot override them.
ALLOWED_FIELDS = {
    "employees": {
        "employee_id", "full_name", "role", "badge_number",
        "dynamic_fields",
    },
    "visitors": {
        "visitor_name", "host_id", "host_name", "dynamic_fields",
        "consent_gained", "status", "check_in_time", "check_out_time",
        "badge_printed",
    },
    "access_logs": {
        "person_type", "person_id", "direction", "timestamp",
        "granted", "reason", "verified_by", "device_id",
    },
}


def get_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sanitize(collection: str, data: dict) -> dict:
    """Drop any field the client is not allowed to set."""
    allowed = ALLOWED_FIELDS.get(collection, set())
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in allowed}


def _parse_object_id(doc_id: str):
    """Return (ObjectId, None) on success or (None, error_message)."""
    if not doc_id:
        return None, "doc_id is required"
    try:
        return ObjectId(doc_id), None
    except (InvalidId, TypeError):
        return None, f"invalid doc_id: {doc_id!r}"


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

@router.post("", response_model=SyncResult)
async def sync_batch(batch: SyncBatch, current_user=Depends(get_current_user)):
    results = []
    tenant_id = current_user.get("tenant_id")
    user_id = str(current_user.get("_id", ""))
    now = get_utc_now()

    if not tenant_id:
        # Legacy account without tenant_id — still process, but log so
        # the issue can be fixed. Rejecting here would break existing
        # deployments during the rollout.
        logger.warning(
            f"Sync request from user {user_id} without tenant_id"
        )

    for op in batch.operations:
        # ---- Guard 1: collection whitelist ----------------------------
        if op.collection not in ALLOWED_COLLECTIONS:
            logger.warning(
                f"Sync rejected: collection {op.collection!r} not allowed "
                f"(user={user_id})"
            )
            results.append({
                "status": "error",
                "reason": f"collection {op.collection!r} is not allowed",
                "operation": op.op,
            })
            continue

        collection = db[op.collection]
        data = _sanitize(op.collection, op.data)

        try:
            # ---- CREATE ----------------------------------------------
            if op.op == "CREATE":
                payload = dict(data)
                # Server-authoritative fields
                payload["tenant_id"] = tenant_id
                payload["synced_by"] = user_id
                payload["created_at"] = now
                payload["updated_at"] = now

                result = await collection.insert_one(payload)
                results.append({
                    "status": "ok",
                    "id": str(result.inserted_id),
                    "operation": op.op,
                })

            # ---- UPDATE ----------------------------------------------
            elif op.op == "UPDATE":
                obj_id, err = _parse_object_id(op.doc_id)
                if err:
                    results.append({
                        "status": "error",
                        "reason": err,
                        "operation": op.op,
                    })
                    continue

                payload = dict(data)
                payload["updated_at"] = now
                # Never let the client change tenant_id on update
                payload.pop("tenant_id", None)

                result = await collection.update_one(
                    {"_id": obj_id, "tenant_id": tenant_id},
                    {"$set": payload},
                )
                results.append({
                    "status": "ok",
                    "modified": result.modified_count,
                    "operation": op.op,
                })

            # ---- DELETE ----------------------------------------------
            elif op.op == "DELETE":
                obj_id, err = _parse_object_id(op.doc_id)
                if err:
                    results.append({
                        "status": "error",
                        "reason": err,
                        "operation": op.op,
                    })
                    continue

                result = await collection.delete_one({
                    "_id": obj_id,
                    "tenant_id": tenant_id,
                })
                results.append({
                    "status": "ok",
                    "deleted": result.deleted_count,
                    "operation": op.op,
                })

            else:
                results.append({
                    "status": "error",
                    "reason": f"unknown operation {op.op!r}",
                    "operation": op.op,
                })

        except Exception as e:
            logger.error(
                f"Sync op failed: {op.op} {op.collection} "
                f"doc_id={op.doc_id!r}: {e}",
                exc_info=True,
            )
            results.append({
                "status": "error",
                "reason": str(e),
                "operation": op.op,
            })

    return SyncResult(success=True, results=results)


@router.get("/health")
async def health():
    return {"status": "ok"}

'''from fastapi import APIRouter, Depends, HTTPException
from ..schemas.sync import SyncBatch, SyncResult
from ..config import db
from .auth import get_current_user
from bson import ObjectId

router = APIRouter(prefix="/sync", tags=["Sync"])

@router.post("", response_model=SyncResult)
async def sync_batch(batch: SyncBatch, current_user=Depends(get_current_user)):
    results = []
    for op in batch.operations:
        collection = db[op.collection]
        try:
            if op.op == "CREATE":
                # Insert without _id (let MongoDB generate)
                result = await collection.insert_one(op.data)
                results.append({"status": "ok", "id": str(result.inserted_id), "operation": op.op})
            elif op.op == "UPDATE":
                # Assume doc_id is the MongoDB _id string
                result = await collection.update_one({"_id": ObjectId(op.doc_id)}, {"$set": op.data})
                results.append({"status": "ok", "modified": result.modified_count, "operation": op.op})
            elif op.op == "DELETE":
                result = await collection.delete_one({"_id": ObjectId(op.doc_id)})
                results.append({"status": "ok", "deleted": result.deleted_count, "operation": op.op})
            else:
                results.append({"status": "error", "reason": "Unknown operation", "operation": op.op})
        except Exception as e:
            results.append({"status": "error", "reason": str(e), "operation": op.op})
    return SyncResult(success=True, results=results)

@router.get("/health")
async def health():
    return {"status": "ok"}'''