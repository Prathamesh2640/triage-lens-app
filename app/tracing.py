"""Sends each run to the owner's private dashboard at Langfuse, as OpenTelemetry JSON."""

import hashlib
import json
import logging
import os

import httpx

from app import db

log = logging.getLogger(__name__)

# Seconds for each part of the request. The visitor waits, because Vercel stops after the reply.
TIMEOUT = 3
KINDS = {"llm": "generation", "tool": "tool", "guard": "guardrail"}


def _id(text: str, length: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]


def _span(run_id: str, position: int, name: str, start: float, end: float, about: dict) -> dict:
    values = {f"langfuse.{key}": value for key, value in about.items()}
    span = {
        "traceId": _id(run_id, 32),
        "spanId": _id(f"{run_id}/{position}", 16),
        "name": name,
        "kind": 1,
        "startTimeUnixNano": str(round(start * 1e9)),
        "endTimeUnixNano": str(round(end * 1e9)),
        "attributes": [
            {"key": key, "value": {"stringValue": v if isinstance(v, str) else json.dumps(v)}}
            for key, v in values.items()
        ],
    }
    return span | ({"parentSpanId": _id(f"{run_id}/0", 16)} if position else {})


def _step_details(step: dict) -> dict:
    level = "ERROR" if step["is_error"] else "WARNING" if step["was_repeat"] else "DEFAULT"
    about = {
        "observation.type": KINDS[step["kind"]],
        "observation.level": level,
        "observation.input": step["args"],
        "observation.output": step["result"],
    }
    if step["kind"] == "llm":
        about |= {
            "observation.model.name": step["name"],
            "observation.usage_details": {
                "input": step["tokens_in"],
                "output": step["tokens_out"],
            },
            "observation.cost_details": {"total": step["cost_usd"]},
        }
    return about


def trace(run: dict, steps: list[dict]) -> dict:
    spans, moment = [], run["created_at"]
    shared = {
        "session.id": run["parent_run_id"] or run["id"],  # A suggestion joins its explanation.
        "environment": "production" if os.getenv("VERCEL") else "local",
        "version": run["prompt_version"],
    }
    for step in steps:
        # Only durations are saved, so the steps are shown without the short gaps between them.
        # At least 1 ms each, or instant steps change places on the screen.
        end = moment + max(step["ms"], 1) / 1000
        about = shared | _step_details(step)
        spans.append(_span(run["id"], step["position"], step["name"], moment, end, about))
        moment = end
    ended_well = run["status"] in ("done", "not_answered")
    about = shared | {
        "trace.name": run["mode"],
        "observation.type": "agent",
        "observation.level": "DEFAULT" if ended_well else "ERROR",
        "observation.status_message": run["stop_reason"] or run["status"],
        "observation.input": f"https://github.com/{run['repo']}/issues/{run['issue_number']}",
        "observation.output": run["result"],
        "trace.metadata.run_id": run["id"],
        "trace.metadata.status": run["status"],
    }
    end = max(moment, run["created_at"] + (run["latency_ms"] or 0) / 1000)
    root = _span(run["id"], 0, run["mode"], run["created_at"], end, about)
    return {"resourceSpans": [{"scopeSpans": [{"spans": [root, *spans]}]}]}


def send(run_id: str) -> None:
    """Does nothing without keys. A problem here is logged and never reaches the visitor."""
    keys = os.getenv("LANGFUSE_PUBLIC_KEY"), os.getenv("LANGFUSE_SECRET_KEY")
    address = os.getenv("LANGFUSE_BASE_URL")
    if not (all(keys) and address):
        return
    try:
        run = db.get_run(run_id)
        if not run:
            return
        reply = httpx.post(
            f"{str(address).rstrip('/')}/api/public/otel/v1/traces",
            json=trace(run, db.get_steps(run_id)),
            auth=(str(keys[0]), str(keys[1])),
            headers={"x-langfuse-ingestion-version": "4"},  # Shown at once, not after 10 minutes.
            timeout=TIMEOUT,
        )
        reply.raise_for_status()
    except Exception:
        log.exception("Run %s could not be sent to the dashboard", run_id)
