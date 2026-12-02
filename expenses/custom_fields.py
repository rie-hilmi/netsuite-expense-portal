"""
Custom fields: one place for how a value is entered, checked, stored, shown and sent.

Stored values (ExpenseReport.custom_values / ExpenseLine.custom_values, by key):
  text -> "abc"          number -> "12.50" (exact decimal as text)
  date -> "2026-11-29"   checkbox -> true/false
  list / ns_list -> {"id": "<option value>", "label": "<label when chosen>"}
The label is kept with list values so old reports still read correctly when an
option is renamed or removed later.
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from django import forms

from .models import CustomField, CustomFieldOption

T = CustomField.Type
PREFIX = "cf_"


def definitions(scope, active_only=True):
    qs = CustomField.objects.filter(scope=scope).prefetch_related("transaction_types", "options")
    if active_only:
        qs = qs.filter(is_active=True)
    return list(qs)


def applicable(fields, transaction_type_id):
    return [f for f in fields if f.applies_to(transaction_type_id)]


def options(field):
    return [o for o in field.options.all() if o.is_active]


# --- forms -------------------------------------------------------------------
def form_field(field, required=None):
    """The Django form field used to enter `field` (web forms and API validation)."""
    common = {"label": field.label, "help_text": field.help_text,
              "required": field.required if required is None else required}
    if field.field_type == T.NUMBER:
        f = forms.DecimalField(max_digits=18, decimal_places=4, **common)
        f.widget.attrs.update(step="any")
    elif field.field_type == T.DATE:
        f = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), **common)
    elif field.field_type == T.CHECKBOX:
        common["required"] = False   # a checkbox is always answered (ticked or not)
        f = forms.BooleanField(**common)
    elif field.is_list:
        f = forms.ChoiceField(choices=[("", "—")] + [(o.value, o.label) for o in options(field)], **common)
    else:
        f = forms.CharField(max_length=300, **common)
    css = "size-4 rounded border-slate-300" if field.field_type == T.CHECKBOX else (
        "select" if field.is_list else "input")
    f.widget.attrs.setdefault("class", css)
    f.custom_field = field
    return f


def initial(field, stored):
    """Stored value -> form initial value (or the field's default for new records)."""
    if stored is None:
        return default(field)
    if field.is_list:
        return stored.get("id") if isinstance(stored, dict) else stored
    return stored


def default(field):
    if not field.default:
        return None
    if field.field_type == T.CHECKBOX:
        return field.default.strip().lower() in ("1", "true", "yes", "y", "checked")
    return field.default


def to_storage(field, value):
    """Cleaned form value -> JSON value (None = no value)."""
    if field.field_type == T.CHECKBOX:
        return bool(value)
    if value in (None, ""):
        return None
    if field.field_type == T.NUMBER:
        return format(Decimal(value).normalize(), "f")
    if field.field_type == T.DATE:
        return value.isoformat()
    if field.is_list:
        label = next((o.label for o in field.options.all() if o.value == value), value)
        return {"id": value, "label": label}
    return str(value).strip()


def add_fields(form, fields, stored=None, transaction_type_id=None, required=True):
    """Add `cf_<key>` fields to a form; required only where the field applies to the transaction type."""
    stored = stored or {}
    for field in fields:
        must = required and field.required and field.applies_to(transaction_type_id)
        f = form_field(field, required=must if transaction_type_id is not None else False)
        f.initial = initial(field, stored.get(field.key))
        form.fields[PREFIX + field.key] = f


def collect(cleaned_data, fields, previous=None):
    """Form cleaned_data -> custom_values. Values of fields not on the form are kept."""
    values = dict(previous or {})
    for field in fields:
        name = PREFIX + field.key
        if name not in cleaned_data:
            continue
        value = to_storage(field, cleaned_data[name])
        if value is None:
            values.pop(field.key, None)
        else:
            values[field.key] = value
    return values


def check_required(form, fields, transaction_type_id):
    """Form.clean() helper: the type may have changed on the form, so check required here."""
    for field in fields:
        name = PREFIX + field.key
        if field.required and field.applies_to(transaction_type_id) and field.field_type != T.CHECKBOX \
                and name in form.fields and form.cleaned_data.get(name) in (None, ""):
            form.add_error(name, f"{field.label} is required.")


# --- API -----------------------------------------------------------------------
def validate(fields, data, transaction_type_id, previous=None, partial=False):
    """
    API input {key: value} -> (custom_values, errors). Unknown keys are errors; with
    partial=True only the keys sent are changed (PATCH).
    """
    data = data or {}
    if not isinstance(data, dict):
        return previous or {}, {"custom_fields": ["Send an object of {key: value}."]}
    by_key = {f.key: f for f in fields}
    errors = {k: ["Unknown custom field."] for k in data if k not in by_key}
    values = dict(previous or {})
    for field in fields:
        if field.key not in data:
            if not partial and field.required and field.applies_to(transaction_type_id) \
                    and field.key not in values and field.field_type != T.CHECKBOX:
                errors[field.key] = ["This field is required."]
            continue
        raw = data[field.key]
        if field.is_list and isinstance(raw, dict):
            raw = raw.get("id")
        f = form_field(field, required=field.required and field.applies_to(transaction_type_id))
        try:
            cleaned = f.clean(f.to_python(raw) if field.field_type == T.CHECKBOX else raw)
        except forms.ValidationError as exc:
            errors[field.key] = exc.messages
            continue
        value = to_storage(field, cleaned)
        if value is None:
            values.pop(field.key, None)
        else:
            values[field.key] = value
    return values, errors


def schema(field) -> dict:
    """Definition for the mobile app (GET /custom-fields/)."""
    return {
        "key": field.key, "label": field.label, "scope": field.scope, "type": field.field_type,
        "required": field.required, "default": default(field), "help_text": field.help_text,
        "order": field.order, "transaction_types": sorted(field.type_ids),
        "options": [{"id": o.value, "label": o.label} for o in options(field)] if field.is_list else [],
    }


# --- display and NetSuite --------------------------------------------------------
def display(field, stored) -> str:
    if stored is None or stored == "":
        return ""
    if field.field_type == T.CHECKBOX:
        return "Yes" if stored else "No"
    if field.is_list:
        return stored.get("label") or stored.get("id", "") if isinstance(stored, dict) else str(stored)
    if field.field_type == T.DATE:
        try:
            return date.fromisoformat(stored).strftime("%d %b %Y")
        except ValueError:
            return str(stored)
    return str(stored)


def to_netsuite(field, stored):
    """Stored value -> value in the NetSuite REST record (None: leave the field out)."""
    if stored is None or stored == "":
        return None
    if field.field_type == T.CHECKBOX:
        return bool(stored)
    if field.field_type == T.NUMBER:
        try:
            return float(Decimal(str(stored)))
        except InvalidOperation:
            return None
    if field.is_list:
        return {"id": stored.get("id") if isinstance(stored, dict) else str(stored)}
    return stored


def netsuite_values(fields, values) -> dict:
    out = {}
    for field in fields:
        if field.ns_field and field.key in values:
            converted = to_netsuite(field, values[field.key])
            if converted is not None:
                out[field.ns_field] = converted
    return out


def rows(fields, values, transaction_type_id=None):
    """[(label, text)] for showing a record's values (only fields that apply or have a value)."""
    return [(f.label, display(f, values.get(f.key))) for f in fields
            if f.key in values or f.applies_to(transaction_type_id)]


def missing_required(fields, values, transaction_type_id):
    return [f for f in fields if f.required and f.applies_to(transaction_type_id)
            and f.field_type != T.CHECKBOX and values.get(f.key) in (None, "")]


__all__ = ["definitions", "add_fields", "collect", "check_required", "validate", "schema", "display",
           "netsuite_values", "rows", "missing_required", "CustomFieldOption", "PREFIX"]


# --- options from NetSuite ------------------------------------------------------
def refresh_options(field, client=None) -> int:
    """Pull a 'List from NetSuite' field's options (id, name) from its custom list or record."""
    from netsuite.client import get_client

    if field.field_type != T.NETSUITE_LIST or not field.ns_list:
        return 0
    client = client or get_client()
    # field.ns_list is validated (customlist_/customrecord_ + [a-z0-9_]) so it is safe in the query
    rows = list(client.suiteql(f"SELECT id, name, isinactive FROM {field.ns_list}"))
    seen = set()
    for n, row in enumerate(sorted(rows, key=lambda r: str(r.get("name", "")).lower())):
        value = str(row["id"])
        seen.add(value)
        CustomFieldOption.objects.update_or_create(field=field, value=value, defaults={
            "label": str(row.get("name") or value)[:255], "is_active": row.get("isinactive") != "T", "order": n})
    field.options.exclude(value__in=seen).update(is_active=False)   # gone in NetSuite: keep, but hide
    return len(rows)


def refresh_all_options(client=None) -> int:
    fields = CustomField.objects.filter(field_type=T.NETSUITE_LIST, is_active=True).exclude(ns_list="")
    return sum(refresh_options(f, client) for f in fields)


# --- conditions in approval rules and category limits -------------------------------------------------
# A rule or limit can require header custom field values: {key: [allowed, ...]} in `custom_conditions`.
# Allowed values: a list option's value, "yes"/"no" for a checkbox, any text (compared ignoring case).
CONDITION_TYPES = {T.LIST, T.NETSUITE_LIST, T.CHECKBOX, T.TEXT, T.NUMBER}
COND_PREFIX = "cond__"


def condition_fields():
    return [f for f in definitions(CustomField.Scope.HEADER) if f.field_type in CONDITION_TYPES]


def condition_value(stored) -> str:
    """A stored value as compared with a condition."""
    if isinstance(stored, dict):
        return str(stored.get("id", "")).lower()
    if isinstance(stored, bool):
        return "yes" if stored else "no"
    return "" if stored is None else str(stored).strip().lower()


def conditions_match(conditions, values) -> bool:
    for key, allowed in (conditions or {}).items():
        if allowed and condition_value((values or {}).get(key)) not in {str(a).strip().lower() for a in allowed}:
            return False
    return True


def conditions_cover(mine, other) -> bool:
    """Every report `other`'s conditions accept is also accepted by `mine` (for rule shadowing)."""
    for key, allowed in (mine or {}).items():
        theirs = (other or {}).get(key)
        if allowed and (not theirs or not {str(v).lower() for v in theirs} <= {str(a).lower() for a in allowed}):
            return False
    return True


def add_condition_fields(form, stored):
    stored = stored or {}
    for f in condition_fields():
        name, current = COND_PREFIX + f.key, stored.get(f.key) or []
        if f.is_list:
            field = forms.MultipleChoiceField(
                label=f.label, required=False, choices=[(o.value, o.label) for o in options(f)],
                widget=forms.CheckboxSelectMultiple(attrs={"class": "size-4 rounded border-slate-300"}),
                help_text="Leave empty for any value.")
            field.initial = current
        elif f.field_type == T.CHECKBOX:
            field = forms.ChoiceField(label=f.label, required=False,
                                      choices=[("", "Any"), ("yes", "Ticked"), ("no", "Not ticked")])
            field.initial = current[0] if current else ""
        else:
            field = forms.CharField(label=f.label, required=False, max_length=500,
                                    help_text="Exact values, separated by commas. Leave empty for any value.")
            field.initial = ", ".join(current)
        field.custom_condition = True
        form.fields[name] = field


def collect_conditions(cleaned_data) -> dict:
    out = {}
    for name, value in cleaned_data.items():
        if not name.startswith(COND_PREFIX) or value in (None, "", []):
            continue
        key = name[len(COND_PREFIX):]
        if isinstance(value, str):
            values = [v.strip() for v in value.split(",") if v.strip()] if "," in value or value else []
        else:
            values = list(value)
        if values:
            out[key] = values
    return out


def describe_conditions(conditions) -> str:
    """'Project code: PRJ-1, PRJ-2 · Billable: yes' for lists and rule descriptions."""
    if not conditions:
        return ""
    fields = {f.key: f for f in definitions(CustomField.Scope.HEADER, active_only=False)}
    parts = []
    for key, allowed in conditions.items():
        f = fields.get(key)
        if f is not None and f.is_list:
            labels = {o.value: o.label for o in f.options.all()}
            shown = [labels.get(v, v) for v in allowed]
        else:
            shown = allowed
        parts.append(f"{f.label if f else key}: {', '.join(shown)}")
    return " · ".join(parts)
