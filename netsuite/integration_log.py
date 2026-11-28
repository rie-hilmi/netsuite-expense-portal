"""
Write IntegrationLog rows for every call between the portal and NetSuite.

Callers describe *what* they are doing with the `activity()` context manager;
the HTTP client records *how* (endpoint, payload, response) automatically:

    with activity("Push expense report", record_type="expense report", record_id=report.pk, report=report):
        client.upsert_record(...)
"""
import contextvars
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field

logger = logging.getLogger("netsuite")

MAX_BODY = 20_000
SECRET_KEYS = {"client_assertion", "client_secret", "password", "token", "access", "refresh", "access_token"}
BULKY_KEYS = {"contents"}  # base64 file content


@dataclass
class Activity:
    name: str = "NetSuite call"
    record_type: str = ""
    record_id: str = ""
    ns_record_id: str = ""
    report: object = None
    extra: dict = field(default_factory=dict)


_current = contextvars.ContextVar("netsuite_activity", default=None)


@contextmanager
def activity(name, *, record_type="", record_id="", ns_record_id="", report=None):
    token = _current.set(Activity(name, record_type, str(record_id or ""), str(ns_record_id or ""), report))
    try:
        yield
    finally:
        _current.reset(token)


def current_activity() -> Activity:
    return _current.get() or Activity()


def redact(value):
    """Copy of a payload that is safe and small enough to store."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in SECRET_KEYS:
                out[k] = "***"
            elif k in BULKY_KEYS and isinstance(v, str):
                out[k] = f"<{len(v)} characters omitted>"
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def _jsonable(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, default=str))


def record_call(*, direction, method, endpoint, payload=None, response_status=None, response_body="",
                success=False, error="", duration_ms=None, ns_record_id="", act=None):
    """Store one call. Never raises: logging must not break the integration itself."""
    from expenses.models import IntegrationLog

    act = act or current_activity()
    try:
        return IntegrationLog.objects.create(
            direction=direction,
            activity=act.name[:100],
            method=method.upper()[:8],
            endpoint=endpoint[:500],
            record_type=act.record_type[:50],
            record_id=act.record_id[:64],
            ns_record_id=(ns_record_id or act.ns_record_id)[:64],
            report=act.report if getattr(act.report, "pk", None) else None,
            request_payload=_jsonable(redact(payload)) if payload is not None else None,
            response_status=response_status,
            response_body=(response_body or "")[:MAX_BODY],
            success=success,
            error=(error or "")[:5000],
            duration_ms=duration_ms,
        )
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not write IntegrationLog")
        return None
