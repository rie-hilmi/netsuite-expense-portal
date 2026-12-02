"""Readable audit trail of a report: who changed what, when and why (django-simple-history)."""
from django.db import models

from .models import ExpenseLine, ExpenseReport

ACTIONS = {"+": "created", "~": "changed", "-": "deleted"}
HIDDEN = {"id", "external_id", "sync_attempts", "report"}


def _label(model, field_name):
    try:
        name = str(model._meta.get_field(field_name).verbose_name)
    except Exception:  # noqa: BLE001
        return field_name
    return name[:1].upper() + name[1:]  # keep "NetSuite" as written


def _value(model, field_name, value, cache):
    if value in (None, ""):
        return "–"
    try:
        field = model._meta.get_field(field_name)
    except Exception:  # noqa: BLE001
        return str(value)
    if isinstance(field, models.ForeignKey):
        key = (field.related_model, value)
        if key not in cache:
            from django.contrib.auth import get_user_model

            from .services import display_name
            obj = field.related_model._default_manager.filter(pk=value).first()
            if obj is None:
                cache[key] = f"#{value}"
            elif isinstance(obj, get_user_model()):
                cache[key] = display_name(obj)
            else:
                cache[key] = str(obj)
        return cache[key]
    if isinstance(field, models.DateTimeField) and hasattr(value, "astimezone"):
        from django.utils import timezone
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M")
    if field.choices:
        return dict(field.flatchoices).get(value, value)
    if isinstance(field, models.FileField):
        return str(value).rsplit("/", 1)[-1].split("_", 1)[-1]
    return str(value)


def _entries(records, model, what, cache):
    out = []
    previous = None
    for record in records:  # oldest first
        changes = []
        if previous is not None and record.history_type == "~":
            for change in record.diff_against(previous).changes:
                if change.field in HIDDEN:
                    continue
                changes.append({
                    "field": _label(model, change.field),
                    "old": _value(model, change.field, change.old, cache),
                    "new": _value(model, change.field, change.new, cache),
                })
        if record.history_type != "~" or changes or record.history_change_reason:
            out.append({
                "when": record.history_date,
                "user": record.history_user,
                "what": what(record),
                "action": ACTIONS.get(record.history_type, record.history_type),
                "reason": record.history_change_reason or "",
                "source": getattr(record, "history_source", "") or "",
                "changes": changes,
            })
        previous = record
    return out


def history_for(report: ExpenseReport) -> list[dict]:
    cache = {}
    entries = _entries(report.history.order_by("history_date", "history_id").select_related("history_user"),
                       ExpenseReport, lambda r: "Report", cache)
    line_records = ExpenseLine.history.filter(report_id=report.pk).order_by("id", "history_date", "history_id") \
        .select_related("history_user")
    by_line = {}
    for record in line_records:
        by_line.setdefault(record.id, []).append(record)
    for line_id, records in by_line.items():
        entries += _entries(records, ExpenseLine,
                            lambda r: f"Line: {r.category} {r.amount} {r.currency}", cache)
    return sorted(entries, key=lambda e: e["when"], reverse=True)
