# app/schemas/sync.py
"""
Pydantic schemas for the /sync batch endpoint.

The client (core/sync_manager.py) sends one operation per request in
`operations`, but the schema supports N operations per batch for future
use and for manual bulk-sync tooling.
"""
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class SyncOperation(BaseModel):
    op: Literal["CREATE", "UPDATE", "DELETE"]
    collection: str
    doc_id: Optional[str] = None
    data: Dict[str, Any] = Field(default_factory=dict)


class SyncBatch(BaseModel):
    operations: List[SyncOperation] = Field(default_factory=list)


class SyncResult(BaseModel):
    success: bool
    results: List[Dict[str, Any]] = Field(default_factory=list)

'''from pydantic import BaseModel
from typing import List, Dict, Any, Optional   # <-- Optional is needed for client_id

class SyncOperation(BaseModel):
    op: str  # 'CREATE', 'UPDATE', 'DELETE'
    collection: str
    doc_id: str
    data: Dict[str, Any]

class SyncBatch(BaseModel):
    operations: List[SyncOperation]
    client_id: Optional[str] = None

class SyncResult(BaseModel):
    success: bool
    results: List[Dict[str, Any]]'''