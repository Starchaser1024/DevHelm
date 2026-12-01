from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol, runtime_checkable

from app.schemas.verifier import VerificationReceipt, VerifierKind


def canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@runtime_checkable
class Verifier(Protocol):
    verifier_kind: VerifierKind
    verifier_name: str

    def verify(self, spec: Any) -> VerificationReceipt: ...
