"""Sequential, byte-sized DataFrame chunks with restartable operation keys."""

import base64
import gzip
import json
from uuid import UUID, uuid4, uuid5

from mainsequence.client.exceptions import raise_for_response

from metatables.client.transfer import (
    TransferConflictError,
    TransferConstraintError,
    TransferLimitError,
    TransferOutcomeUnknown,
    TransferWriteError,
)
from metatables.client.transport import data_request, effective_transfer_limits


def _refused_write(response, chunk):
    """The error of a 409 that says why the chunk was not written, else None.

    A constraint refused a row (#157), or the database failed a step of the write (#201).
    An API from before #201 answers the second with its code alone.
    """
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if not isinstance(detail, dict):
        return None
    if detail.get("code") == "time_index_constraint_violation":
        return TransferConstraintError(
            f"{chunk}: {detail['message']} Nothing of the chunk was written.",
            kind=detail["kind"], constraint=detail.get("constraint"),
            columns=detail.get("columns") or (), value=detail.get("value"),
        )
    if detail.get("code") == "physical_time_index_write_failed":
        transient, trace_id = detail.get("transient"), detail.get("trace_id")
        return TransferWriteError(
            f"{chunk}: {detail['message']} Nothing of the chunk was written."
            + (" The cause may pass on its own." if transient else "")
            + (f" API trace {trace_id}." if trace_id else ""),
            step=detail["step"], cause=detail["cause"], transient=transient,
            database_code=detail.get("database_code"), trace_id=trace_id,
        )
    return None


def upload_frame(resource, frame, *, deadline_seconds=60, **kwargs):
    import time

    from metatables.client.transfer import operation_deadline, remaining_seconds
    token = operation_deadline.set(time.monotonic() + remaining_seconds(deadline_seconds))
    try:
        return _upload_frame(resource, frame, **kwargs)
    finally:
        operation_deadline.reset(token)


def _upload_frame(resource, frame, *, update_uid, chunk_size, overwrite,
                 prepare=None, operation_id=None, retry_failed=False,
                 update_statistics=None, on_statistics=None):
    limits = effective_transfer_limits(resource)
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    chunk_size = min(chunk_size, limits.max_chunk_rows)
    operation_id = UUID(str(operation_id)) if operation_id else uuid4()
    if retry_failed and not limits.chunk_receipts:
        raise ValueError("The server does not support receipt-based recovery.")
    url = resource.get_object_url() + f"/{update_uid}/insert-data-into-table/"
    session = resource.build_session()
    completed = 0

    def send(rows, start, last=False):
        nonlocal completed
        from metatables.client.transfer import remaining_seconds
        remaining_seconds()
        decoded = ("[" + ",".join(rows) + "]").encode()
        compressed = gzip.compress(decoded, mtime=0)
        data = base64.b64encode(compressed).decode("ascii")
        key = uuid5(operation_id, f"rows-v1:{start}")
        body = dict(data=data, overwrite=overwrite, chunk_index=0, total_chunks=1)
        if last and update_statistics is not None:
            body["update_statistics"] = update_statistics
        if limits.chunk_receipts:
            body.update(operation_id=str(operation_id), chunk_key=str(key), retry_failed=retry_failed)
        fits = (len(decoded) <= limits.max_decoded_bytes
                and len(compressed) <= limits.max_compressed_bytes
                and len(data) <= limits.max_encoded_bytes
                and len(json.dumps(body).encode()) <= limits.max_request_bytes)
        try:
            response = data_request(
                s=session, loaders=resource.LOADERS, r_type="POST", url=url,
                payload={"json": body}, operation_id=str(operation_id), chunk_key=str(key),
            ) if fits else None
            if response is None or response.status_code == 413:
                if len(rows) == 1:
                    raise TransferLimitError("A single upload row exceeds the server transfer limits.")
                midpoint = len(rows) // 2
                send(rows[:midpoint], start)
                send(rows[midpoint:], start + midpoint, last)
                return
            if response.status_code == 409:
                refused = _refused_write(response, f"Upload {operation_id}, chunk {key}")
                if refused is not None:
                    raise refused
            if response.status_code == 409 and limits.chunk_receipts:
                raise TransferConflictError(
                    f"Upload {operation_id}, chunk {key}: {response.text}. Inspect upload_receipt()."
                )
            if response.status_code >= 500:
                raise TransferOutcomeUnknown(
                    "The server could not confirm the chunk; inspect its receipt before resubmitting.",
                    operation_id=str(operation_id), chunk_key=str(key), completed_chunks=completed,
                )
            if response.status_code not in (200, 204):
                raise_for_response(response)
            completed += 1
            if last and on_statistics is not None and response.status_code == 200:
                on_statistics(response.json())
        except Exception as exc:
            # Preserve recovery information even for a later validation error.
            exc.operation_id = str(operation_id)
            exc.chunk_key = str(key)
            exc.completed_chunks = completed
            raise

    rows, size, start = [], 2, 0
    for block_start in range(0, len(frame), chunk_size):
        block = frame.iloc[block_start:block_start + chunk_size]
        if prepare:
            block = prepare(block)
        for position in range(len(block)):
            row = block.iloc[position:position + 1].to_json(orient="records", date_format="iso")[1:-1]
            row_size = len(row.encode("utf-8"))
            if row_size > limits.max_row_bytes:
                error = TransferLimitError(f"Upload row {block_start + position} exceeds max_row_bytes.")
                error.operation_id, error.completed_chunks = str(operation_id), completed
                raise error
            if rows and (len(rows) >= chunk_size or size + row_size + 1 > limits.max_decoded_bytes):
                send(rows, start)
                start += len(rows)
                rows, size = [], 2
            rows.append(row)
            size += row_size + 1
    if rows:
        send(rows, start, last=True)
    return str(operation_id)
