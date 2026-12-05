"""The errors the engine raises: a refusal of the simulator, and an answer of the node."""
from __future__ import annotations

from typing import Optional


class NotSimulated(NotImplementedError):
    """The API or option is outside what this simulator covers (see docs/limits.md)."""


class Failure(Exception):
    def __init__(self, status: int, kind: str, reason: str, in_search: bool = False, cause: Optional[dict] = None,
                 **extra):
        super().__init__(reason)
        self.status, self.kind, self.reason, self.cause, self.extra = status, kind, reason, cause, extra
        self.shard = in_search          # raised while a shard ran a search: wrapped as "all shards failed"

    def body(self, index: Optional["Index"] = None) -> dict:
        root = {"type": self.kind, "reason": self.reason, **self.extra}
        if self.shard and index is not None:
            inner = {**root, **({"caused_by": self.cause} if self.cause else {})}
            if self.kind == "query_shard_exception":
                root.update(index=index.name, index_uuid=index.uuid)
                inner = {**root, **({"caused_by": self.cause} if self.cause else {})}
            err = {"root_cause": [root], "type": "search_phase_execution_exception", "reason": "all shards failed",
                   "phase": "query", "grouped": True,
                   "failed_shards": [{"shard": 0, "index": index.name, "node": "simulatedNode0000000000", "reason": inner}]}
            if self.kind != "query_shard_exception":
                err["caused_by"] = {**inner, "caused_by": inner}
            return {"error": err, "status": self.status}
        err = {"root_cause": [root], **root}
        if self.cause:
            err["caused_by"] = self.cause
        return {"error": err, "status": self.status}


def bad(reason: str, **kw) -> Failure:
    return Failure(400, "illegal_argument_exception", reason, **kw)


def parsing(reason: str) -> Failure:
    return Failure(400, "parsing_exception", reason, line=1, col=1)
