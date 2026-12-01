from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import StreamEvent

DEFAULT_TERMINAL_EVENTS = frozenset({"job.completed", "job.superseded", "job.dlq", "final", "error"})


def append_stream_event(
    db: Session,
    *,
    stream_key: str,
    event_type: str,
    payload: dict[str, Any],
    commit: bool = True,
) -> StreamEvent:
    row = StreamEvent(
        stream_key=stream_key,
        event_type=event_type,
        payload_json=payload,
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row


def format_sse_event(event_id: int, event_type: str, payload: dict[str, Any]) -> str:
    return f"id: {event_id}\nevent: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def parse_last_event_id(header_value: str | None, query_value: int | None = None) -> int:
    if query_value is not None:
        return max(0, int(query_value))
    if not header_value or not header_value.strip():
        return 0
    try:
        return max(0, int(header_value.strip()))
    except ValueError:
        return 0


def list_stream_events_after(
    db: Session,
    *,
    stream_key: str,
    last_event_id: int = 0,
    limit: int = 200,
) -> list[StreamEvent]:
    return (
        db.query(StreamEvent)
        .filter(StreamEvent.stream_key == stream_key, StreamEvent.id > last_event_id)
        .order_by(StreamEvent.id.asc())
        .limit(limit)
        .all()
    )


async def iter_resumable_sse(
    session_factory: Callable[[], Session],
    *,
    stream_key: str,
    last_event_id: int = 0,
    terminal_events: frozenset[str] = DEFAULT_TERMINAL_EVENTS,
    poll_interval: float = 0.1,
    max_idle_seconds: float = 15.0,
) -> AsyncIterator[str]:
    cursor = max(0, int(last_event_id))
    last_activity = time.monotonic()

    while True:
        with session_factory() as db:
            rows = list_stream_events_after(db, stream_key=stream_key, last_event_id=cursor)

        if rows:
            last_activity = time.monotonic()
            for row in rows:
                cursor = int(row.id)
                yield format_sse_event(cursor, row.event_type, row.payload_json or {})
                if row.event_type in terminal_events:
                    return
            continue

        if (time.monotonic() - last_activity) >= max_idle_seconds:
            yield ": keepalive-timeout\n\n"
            return

        await asyncio.sleep(poll_interval)
