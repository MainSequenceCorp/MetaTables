"""Atomic durable claims. A missing acknowledgement never authorizes replay."""

import hashlib
import json
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from .models import UploadReceipt, utc_now


class ReceiptError(ValueError):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail
        super().__init__(str(detail))


def claim(session, *, payload, actor, table, update_uid, records):
    if payload.chunk_key is None:
        return None
    digest = hashlib.sha256(b"metatables-upload-v1\n")
    for record in records:
        digest.update(json.dumps(record, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False, allow_nan=False).encode())
        digest.update(b"\n")
    fields = dict(operation_uid=payload.operation_id, actor_uid=actor.user_uid,
                  source_uid=table.data_source_uid, table_uid=table.uid, update_uid=update_uid,
                  overwrite=payload.overwrite, digest=digest.hexdigest())
    existing = session.get(UploadReceipt, payload.chunk_key, with_for_update=True)
    if existing is None:
        attempt = uuid4()
        session.add(UploadReceipt(key=payload.chunk_key, status="running", attempt_uid=attempt, **fields))
        try:
            session.commit()  # Durable intent BEFORE any physical work.
            session.info["upload_claim_attempt"] = attempt
            return "claimed"
        except IntegrityError:
            session.rollback()
            existing = session.get(UploadReceipt, payload.chunk_key, with_for_update=True)
            if existing is None:
                raise
    if existing.actor_uid != actor.user_uid:
        raise ReceiptError(404, "upload_receipt_not_found")
    if any(getattr(existing, key) != value for key, value in fields.items()):
        raise ReceiptError(409, "upload_key_conflict")
    if existing.status == "applied":
        # Admission always precedes receipt locks during execution/reconciliation.
        # Drop this inspection lock before reacquiring shared admission.
        session.commit()
        return "applied"
    if existing.status == "failed" and payload.retry_failed:
        existing.status = "running"
        existing.attempt_uid = uuid4()
        attempt = existing.attempt_uid
        existing.updated_at = utc_now()
        session.commit()
        session.info["upload_claim_attempt"] = attempt
        return "claimed"
    raise ReceiptError(409, {"code": "upload_" + existing.status, "chunk_key": str(existing.key)})


def finish(session, key, status):
    if key is not None:
        receipt = session.get(UploadReceipt, key, with_for_update=True, populate_existing=True)
        attempt = session.info.get("upload_claim_attempt")
        if attempt is not None and receipt.attempt_uid != attempt:
            return  # An operator fenced this attempt; never overwrite its successor.
        receipt.status = status
        receipt.updated_at = utc_now()
