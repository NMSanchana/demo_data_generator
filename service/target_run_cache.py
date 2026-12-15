"""Temporary ERP responses for ONE run. Nothing here writes to disk or a database."""

from copy import deepcopy
from dataclasses import dataclass
import json
import time


@dataclass(frozen=True)
class RunScope:
    profile_id: str
    run_id: str
    target_id: str
    api_host: str
    database: str
    identity: str

    @classmethod
    def from_session(cls, profile_id, run_id, session):
        # Include the whole non-secret context: user permissions also affect pickers.
        names = {"clientid", "companyid", "branchid", "ouid", "organizationunitid", "tenantid", "userid", "usercode",
                 "workouid", "workbranchid", "workcompanyid"}
        context = {k: v for k, v in session.header.items() if k.lower() in names}
        return cls(profile_id, run_id, session.target_id, session.api_host.rstrip("/"),
                   session.database or "", json.dumps(context, sort_keys=True, default=str))

    def durable_context(self):
        """Identity only, for push progress/recovery. Never includes login tokens or responses."""
        return {"profile_id": self.profile_id, "target_id": self.target_id,
                "api_host": self.api_host, "database": self.database, "identity": self.identity}


class RunCache:
    def __init__(self, scope: RunScope, ttl_seconds=300):
        self.scope = scope
        self.ttl_seconds = ttl_seconds
        self._entries = {}

    def get(self, key):
        entry = self._entries.get(key)
        if entry is None:
            return None
        when, value = entry
        if time.monotonic() - when >= self.ttl_seconds:
            self._entries.pop(key, None)
            return None
        return deepcopy(value)

    def put(self, key, value):
        self._entries[key] = (time.monotonic(), deepcopy(value))

    def invalidate_lookups(self):
        for key in list(self._entries):
            if isinstance(key, tuple) and key[0] in {"lookup", "sql"}:
                self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()
