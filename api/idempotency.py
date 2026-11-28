"""
Idempotency keys for unsafe API requests (POST, PUT, PATCH, DELETE).

The mobile app sends a unique `Idempotency-Key` header (e.g. a UUID) per user
action and reuses it when it retries the same action. Then:

* first request: executed normally; the response is stored;
* retry after it finished: the stored response is returned unchanged, with the
  header `Idempotent-Replayed: true` (nothing runs twice);
* retry while the first is still running: 409 Conflict, try again shortly;
* same key with a different request: 422, the key is being misused;
* server error (5xx): nothing is stored, so the retry runs again.

Keys belong to the user (another user's key never matches) and expire after
IDEMPOTENCY_KEY_TTL_HOURS. The header is optional.
"""
import hashlib
import json
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from expenses.models import IdempotencyKey

HEADER = "Idempotency-Key"
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
NOT_STORED = {status.HTTP_409_CONFLICT, status.HTTP_429_TOO_MANY_REQUESTS}


class IdempotencyInFlight(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A request with this Idempotency-Key is still being processed. Retry shortly."
    default_code = "idempotency_in_flight"


class IdempotencyKeyReused(APIException):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "This Idempotency-Key was already used for a different request."
    default_code = "idempotency_key_reused"


class InvalidIdempotencyKey(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "Idempotency-Key must be 1-255 printable characters."
    default_code = "invalid_idempotency_key"


class _Replay(Exception):
    def __init__(self, record):
        self.record = record


def _fingerprint(request) -> str:
    """Method + path, plus the body for JSON requests. Multipart uploads are matched on method + path."""
    digest = hashlib.sha256(f"{request.method} {request.path}".encode())
    if (request.content_type or "").startswith("application/json"):
        try:
            body = json.loads(request.body or b"{}")
            digest.update(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())
        except ValueError:
            digest.update(request.body)
    return digest.hexdigest()


class IdempotencyMixin:
    """Add to API views; only acts when the client sends an Idempotency-Key header."""

    def initial(self, request, *args, **kwargs):
        self._idempotency_record = None
        super().initial(request, *args, **kwargs)  # authentication, permissions, throttling first
        key = request.headers.get(HEADER)
        if key is None or request.method not in UNSAFE or not request.user.is_authenticated:
            return
        if not (0 < len(key) <= 255) or not key.isprintable():
            raise InvalidIdempotencyKey()
        fingerprint = _fingerprint(request._request)
        expiry = timezone.now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
        IdempotencyKey.objects.filter(user=request.user, key=key, created_at__lt=expiry).delete()
        try:
            with transaction.atomic():
                self._idempotency_record = IdempotencyKey.objects.create(
                    user=request.user, key=key, method=request.method, path=request.path[:500],
                    fingerprint=fingerprint)
        except IntegrityError:
            existing = IdempotencyKey.objects.get(user=request.user, key=key)
            if existing.fingerprint != fingerprint:
                raise IdempotencyKeyReused()
            if not existing.completed:
                raise IdempotencyInFlight()
            raise _Replay(existing)

    def handle_exception(self, exc):
        if isinstance(exc, _Replay):
            record = exc.record
            response = Response(record.response_body, status=record.response_status)
            response["Idempotent-Replayed"] = "true"
            return response
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        record = getattr(self, "_idempotency_record", None)
        if record is None:
            return response
        if response.status_code >= 500 or response.status_code in NOT_STORED:
            record.delete()  # let the client retry for real
        else:
            data = getattr(response, "data", None)
            record.response_body = json.loads(JSONRenderer().render(data)) if data is not None else None
            record.response_status = response.status_code
            record.completed = True
            record.save(update_fields=["response_body", "response_status", "completed"])
        self._idempotency_record = None
        return response


def add_idempotency_header(result, generator, request, public):
    """drf-spectacular postprocessing hook: document the header on every unsafe operation."""
    param = {
        "in": "header", "name": HEADER, "required": False, "schema": {"type": "string", "maxLength": 255},
        "description": "Optional. A unique value (e.g. a UUID) per user action, reused on retries of that "
                       "action. A retry returns the original response with `Idempotent-Replayed: true` "
                       "instead of repeating it.",
    }
    for path, operations in result.get("paths", {}).items():
        if "/netsuite/" in path or "/auth/" in path:
            continue
        for method, operation in operations.items():
            if method.upper() in UNSAFE:
                operation.setdefault("parameters", []).append(param)
    return result
