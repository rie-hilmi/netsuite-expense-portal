"""
Audit trail (django-simple-history) shared by every app.

* `audit_trail(...)` adds history to a model: every create, change and delete is kept with the user and the
  time, plus `history_source`: where the change came from (web, api, job or system).
* The source is a context variable: the web and API middleware set it per request, background jobs set it in
  `tenants.jobs.run_in_tenant`, anything else (management commands, migrations, NetSuite sync run by hand) is
  "system".
* Deleted records keep their last values in the history (history type "-"): Setup → Deleted records
  (expenses/deleted_records.py) lists them.
"""
from contextvars import ContextVar

from django.db import models
from django.dispatch import receiver
from simple_history.models import HistoricalRecords
from simple_history.signals import pre_create_historical_record

SOURCES = {"web": "Web", "api": "API", "job": "Background job", "system": "System"}
_source = ContextVar("audit_source", default="system")


def set_source(source):
    return _source.set(source)


def reset_source(token):
    _source.reset(token)


def current_source() -> str:
    return _source.get()


class HistorySource(models.Model):
    """Extra column on every historical table: where the change was made."""

    history_source = models.CharField(max_length=8, blank=True, default="",
                                      help_text="web, api, job or system")

    class Meta:
        abstract = True


def history_user(instance=None, request=None, **kwargs):
    """The portal user behind a change; None for NetSuite, background jobs and API keys."""
    from django.contrib.auth import get_user_model

    user = getattr(request, "user", None)
    return user if isinstance(user, get_user_model()) and user.is_authenticated else None


def audit_trail(**kwargs):
    return HistoricalRecords(get_user=history_user, bases=[HistorySource], **kwargs)


@receiver(pre_create_historical_record)
def _record_source(sender, history_instance=None, **kwargs):
    if history_instance is not None and hasattr(history_instance, "history_source"):
        history_instance.history_source = current_source()


class AuditSourceMiddleware:
    """Marks changes made during a request as web or API changes."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = set_source("api" if request.path.startswith("/api/") else "web")
        try:
            return self.get_response(request)
        finally:
            reset_source(token)
