"""
Setup → Deleted records (like NetSuite's Deleted Record search): every record of the account that was
deleted, from the audit history (django-simple-history keeps a last "-" row with all values, who and when).

* Covers every model with `history = audit_trail()` that belongs to an account.
* Parts deleted together with their parent (lines with their report, steps with their rule, options with their
  custom field) are shown under the parent, not as rows of their own.
* Visible to account administrators and roles with the permission "Deleted records: View".
"""
import csv
from datetime import timedelta

from django.apps import apps
from django.http import HttpResponse
from django.utils import timezone

from tenants.audit import SOURCES
from tenants.scoping import TenantOwned, TenantScoped

LIMIT = 5000                        # rows read per record type (newest first)
CHILD_WINDOW = timedelta(minutes=2)  # a part deleted this close to its parent belongs to that deletion


def _types():
    """{key: (label, model)} for account records with an audit history."""
    from tenants.models import NetSuiteConnection

    out = {}
    for model in apps.get_models():
        if not hasattr(model, "history") or model._meta.app_label not in ("expenses", "tenants"):
            continue
        if not (issubclass(model, (TenantOwned, TenantScoped)) or model is NetSuiteConnection):
            continue
        out[model._meta.model_name] = (str(model._meta.verbose_name).capitalize(), model)
    return dict(sorted(out.items(), key=lambda kv: kv[1][0]))


def type_choices():
    return [(key, label) for key, (label, _model) in _types().items()]


def _parent_field(model):
    path = getattr(model, "TENANT_PATH", "tenant") or "tenant"
    return None if path == "tenant" else path.split("__")[0]


def _tenant_history(model, tenant):
    """Historical rows of `model` that belong to `tenant` (also for parts whose parent is gone)."""
    hist = model.history.model
    names = {f.name for f in hist._meta.fields}
    if "tenant" in names:
        return hist.objects.filter(tenant_id=tenant.pk)
    parent_name = _parent_field(model)
    parent = model._meta.get_field(parent_name).related_model
    ids = set(parent.all_tenants.filter(tenant=tenant).values_list("pk", flat=True))
    if hasattr(parent, "history"):
        ids |= set(parent.history.filter(tenant_id=tenant.pk).values_list("id", flat=True))
    return hist.objects.filter(**{f"{parent_name}_id__in": ids})


def _name(record, label):
    try:
        instance = record.instance
        reference = getattr(instance, "reference", None) if hasattr(type(instance), "reference") else None
        text = f"{reference} · {instance.employee.name}" if reference else str(instance)
    except Exception:  # noqa: BLE001 - a related record may be gone too
        text = ""
    return text or f"{label} #{record.id}"


def deleted(tenant, kind="", user_id=None, date_from=None, date_to=None):
    """Newest first: [{key, label, id, history_id, name, when, user, source, parts: [..]}]."""
    types = _types()
    rows, parts = [], []
    for key, (label, model) in types.items():
        parent = _parent_field(model)
        parent_key = model._meta.get_field(parent).related_model._meta.model_name if parent else ""
        if kind and key != kind and parent_key != kind:      # a type: its records and their parts
            continue
        qs = _tenant_history(model, tenant).filter(history_type="-")
        if user_id:
            qs = qs.filter(history_user_id=user_id)
        if date_from:
            qs = qs.filter(history_date__date__gte=date_from)
        if date_to:
            qs = qs.filter(history_date__date__lte=date_to)
        for record in qs.select_related("history_user").order_by("-history_date")[:LIMIT]:
            row = {"key": key, "label": label, "id": record.id, "history_id": record.history_id, "record": record,
                   "when": record.history_date, "user": record.history_user,
                   "source": SOURCES.get(getattr(record, "history_source", ""), ""), "parts": [],
                   "parent": (_parent_field(model), getattr(record, f"{_parent_field(model)}_id", None))
                   if _parent_field(model) else None}
            (parts if row["parent"] else rows).append(row)
    by_parent = {(r["key"], r["id"]): r for r in rows}
    for part in parts:
        parent_key = types[part["key"]][1]._meta.get_field(part["parent"][0]).related_model._meta.model_name
        owner = by_parent.get((parent_key, part["parent"][1]))
        if owner is not None and abs(owner["when"] - part["when"]) <= CHILD_WINDOW:
            owner["parts"].append(part)
        elif not kind or kind == part["key"]:
            rows.append(part)
    return sorted(rows, key=lambda r: r["when"], reverse=True)


def name_rows(rows):
    """Fill in display names (needs the related records, so only for the rows actually shown)."""
    for row in rows:
        if "name" not in row:
            row["name"] = _name(row["record"], row["label"])
            name_rows(row["parts"])
    return rows


def detail(tenant, key, history_id):
    """(row, values, earlier history) of one deleted record, or None."""
    from .audit import _entries, _label, _value

    types = _types()
    if key not in types:
        return None
    label, model = types[key]
    record = _tenant_history(model, tenant).filter(history_id=history_id, history_type="-").first()
    if record is None:
        return None
    cache, values = {}, []
    for field in model._meta.concrete_fields:
        if field.name in ("tenant", "id") or not hasattr(record, field.attname):
            continue
        raw = getattr(record, field.attname)
        if isinstance(raw, bool):
            shown = "Yes" if raw else "No"
        elif raw in ({}, []):
            shown = "–"
        else:
            shown = _value(model, field.name, raw, cache)
        values.append({"label": _label(model, field.name), "value": shown})
    history = _entries(model.history.filter(id=record.id).order_by("history_date", "history_id")
                       .select_related("history_user"), model, lambda r: label, cache)
    row = {"key": key, "label": label, "id": record.id, "name": _name(record, label), "when": record.history_date,
           "user": record.history_user, "source": SOURCES.get(getattr(record, "history_source", ""), "")}
    parts = []
    for part_key, (part_label, part_model) in types.items():
        parent = _parent_field(part_model)
        if parent and part_model._meta.get_field(parent).related_model is model:
            for p in part_model.history.filter(history_type="-", **{f"{parent}_id": record.id}).order_by("history_id"):
                parts.append({"label": part_label, "name": _name(p, part_label), "when": p.history_date})
    return row, values, sorted(history, key=lambda e: e["when"], reverse=True), parts


def to_csv(rows, filename="deleted-records.csv"):
    from .services import display_name

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write("﻿")
    writer = csv.writer(response)
    writer.writerow(["Deleted at", "Record type", "Record", "Internal ID", "Deleted by", "From", "Deleted with it"])
    for r in name_rows(rows):
        writer.writerow([timezone.localtime(r["when"]).strftime("%Y-%m-%d %H:%M:%S"), r["label"], r["name"], r["id"],
                         display_name(r["user"]) if r["user"] else "System", r["source"],
                         "; ".join(f"{p['label']}: {p['name']}" for p in r["parts"])])
    return response
