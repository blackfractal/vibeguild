"""Bounded notification wait. With --ack it acknowledges only the batch the caller names (already consumed);
with --deliver it returns the next batch's content but never acknowledges it."""
from __future__ import annotations
import math
import time
import uuid

from .core import FileLock, Problem


RETRYABLE = ("transport", "server")
POLL_MARGIN = 1


def tripwire(request, endpoint, project, agent, session, credential, location, after, max_seconds=300, backoff=(2, 5, 10),
             deliver=False, ack=None, pending=None):
    if after < 0 or not math.isfinite(max_seconds) or max_seconds <= 0:
        raise Problem("tripwire requires --after >= 0 and a finite --max-seconds > 0")
    if pending is not None and ack is None:
        raise Problem("--pending goes with --ack")
    # Canonical UUIDs also keep the local lock path independent of caller spelling.
    identity = "_".join(str(uuid.UUID(value)) for value in (project, agent, session))
    lock = FileLock(location / "tripwires" / (identity + ".lock"), "A tripwire already owns this session; collect or stop it before rearming")
    try:
        deadline = time.monotonic() + max_seconds

        def call(route, body, timeout):
            # Retries reuse the same body, so a mutating deliver keeps its request_id and replays instead of repeating.
            failures = 0
            while True:
                try:
                    return request(endpoint, route, body, credential, timeout=timeout, deadline=deadline)
                except Problem as exc:
                    failures += 1
                    if getattr(exc, "kind", None) not in RETRYABLE or failures > len(backoff) or time.monotonic() + backoff[failures-1] >= deadline:
                        raise
                    time.sleep(backoff[failures-1])

        def delivery(body):
            result = call("/api/deliver", {"project": project, "request_id": str(uuid.uuid4()), **body}, 30)
            control = result.get("control") if isinstance(result, dict) else None
            if (not isinstance(control, dict) or any(type(control.get(key)) is not bool for key in ("paused", "agent_paused", "budget_paused")) or
                    result.get("pending_batch") is not None and not isinstance(result["pending_batch"], str) or
                    result.get("batch_id") is not None and (not isinstance(result["batch_id"], str) or type(result.get("through")) is not int or not isinstance(result.get("messages"), list))):
                raise Problem("Malformed deliver response (or coordinator needs updating); monitoring stopped")
            if result.get("pending_batch"):
                raise Problem(f"Unacknowledged batch {result['pending_batch']}; consume/recover it before rearming. Nothing was acknowledged.")
            return result

        def paused(control):
            return any(control.get(key) for key in ("paused", "agent_paused", "budget_paused"))

        if ack is not None:
            # Acknowledge the consumed batch; anything already waiting comes back at once.
            acked = delivery({"ack": ack, **({"pending": pending} if pending is not None else {})})
            if paused(acked["control"]):
                return {**acked, "reason": "paused"}
            if acked.get("batch_id"):
                return {"reason": "changed", "seq": acked["through"], "control": acked["control"], "pending_batch": None, "delivery": acked}
            after = max(after, acked.get("through", after))
        first = True
        while True:
            remaining = deadline - time.monotonic()
            # The server-side wait ends POLL_MARGIN before the deadline; request() enforces the deadline absolutely.
            poll = 0 if first else min(30, max(0, remaining - POLL_MARGIN))
            result = call("/api/watch", {"project": project, "after": after, "timeout": poll}, poll + 10)
            first = False
            control = result.get("control") if isinstance(result, dict) else None
            if (not isinstance(result, dict) or type(result.get("changed")) is not bool or
                    type(result.get("seq")) is not int or result["seq"] < after or
                    not isinstance(control, dict) or
                    any(type(control.get(key)) is not bool for key in ("paused", "agent_paused", "budget_paused")) or
                    "pending_batch" not in result or
                    result["pending_batch"] is not None and not isinstance(result["pending_batch"], str)):
                raise Problem("Malformed watch response (or coordinator needs updating); monitoring stopped")
            if result["pending_batch"] is not None:
                raise Problem(f"Unacknowledged batch {result['pending_batch']}; consume/recover it before rearming. Nothing was acknowledged.")
            if paused(control):
                return {**result, "reason": "paused"}
            if result["changed"]:
                if not deliver:
                    return {**result, "reason": "changed"}
                content = delivery({})
                if paused(content["control"]):
                    return {**result, "control": content["control"], "reason": "paused"}
                if content.get("batch_id"):
                    return {**result, "control": content["control"], "reason": "changed", "delivery": content}
                # Nothing deliverable (for example another agent's resume): keep waiting from the coordinator's cursor.
            if deadline - time.monotonic() < POLL_MARGIN:
                return {**result, "reason": "timeout"}
            after = result["seq"]
    finally:
        lock.close()
