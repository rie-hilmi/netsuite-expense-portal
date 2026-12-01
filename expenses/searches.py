"""
Saved searches, like NetSuite's: a search type, criteria, result columns (optionally
summarised), sorting and an audience.

* Fields are registered per search type (expense report, or expense report line with
  the report's fields too), including the account's custom fields.
* Every search starts from what the person running it may see
  (services.visible_reports), so sharing a search never shares more data.
* Criteria and plain results run in the database. Summaries (group / count / sum /
  min / max / average) are computed in Python over at most SUMMARY_LIMIT rows, which
  also lets them group by computed columns such as "Pending with".
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable

from django.core.exceptions import ValidationError
from django.db.models import (
    Case, CharField, DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, LPad, NullIf, Trim, TruncDate
from django.utils import formats, timezone

SUMMARY_LIMIT = 20000
PAGE_SIZE = 50
MONEY = DecimalField(max_digits=20, decimal_places=2)

TEXT_OPS = [("contains", "contains"), ("is", "is"), ("starts", "starts with"),
            ("empty", "is empty"), ("not_empty", "is not empty")]
NUMBER_OPS = [("eq", "="), ("ne", "≠"), ("gt", ">"), ("gte", "≥"), ("lt", "<"), ("lte", "≤"),
              ("between", "between"), ("empty", "is empty"), ("not_empty", "is not empty")]
DAYS_OPS = [("eq", "="), ("gt", ">"), ("gte", "≥"), ("lt", "<"), ("lte", "≤"), ("between", "between")]
DATE_OPS = [("relative", "is in"), ("on", "on"), ("before", "before"), ("after", "after"),
            ("on_or_before", "on or before"), ("on_or_after", "on or after"), ("within", "within"),
            ("empty", "is empty"), ("not_empty", "is not empty")]
LIST_OPS = [("any_of", "any of"), ("none_of", "none of"), ("empty", "is empty"), ("not_empty", "is not empty")]
TREE_OPS = [("any_of_tree", "any of, including children"), *LIST_OPS]
BOOL_OPS = [("true", "is true"), ("false", "is false")]
OPS = {"text": TEXT_OPS, "number": NUMBER_OPS, "money": NUMBER_OPS, "date": DATE_OPS, "days": DAYS_OPS,
       "list": LIST_OPS, "tree": TREE_OPS, "bool": BOOL_OPS, "computed": []}

RELATIVE_DATES = [
    ("today", "today"), ("yesterday", "yesterday"), ("this_week", "this week"), ("last_week", "last week"),
    ("this_month", "this month"), ("last_month", "last month"), ("this_year", "this year"),
    ("last_year", "last year"), ("last_7_days", "the last 7 days"), ("last_30_days", "the last 30 days"),
    ("last_90_days", "the last 90 days"),
]
SUMMARIES = [("group", "Group"), ("count", "Count"), ("sum", "Sum"), ("min", "Minimum"), ("max", "Maximum"),
             ("avg", "Average")]
AGING_BUCKETS = ["0–30 days", "31–60 days", "61–90 days", "Over 90 days"]


# ---------------------------------------------------------------------------
# Fields
# ---------------------------------------------------------------------------
@dataclass
class Field:
    key: str
    label: str
    kind: str                      # text, number, money, date, days, list, tree, bool, computed
    filter: Callable = None        # () -> expression used in criteria (and as value when `value` is None)
    value: Callable = None         # () -> expression shown in results
    choices: Callable = None       # () -> [(value, label)] for list/tree fields
    sort: Callable = None          # () -> expression to sort by (default: the value)
    compute: Callable = None       # computed fields: (row values, report, today) -> value
    needs: tuple = ()              # computed fields: other field keys they need
    group: str = "Report"          # heading in the field pickers

    def value_expr(self):
        return (self.value or self.filter)() if (self.value or self.filter) else None

    @property
    def filterable(self):
        return self.kind != "computed"

    @property
    def sortable(self):
        return self.kind != "computed" or self.sort is not None


def _user_name(path):
    return Coalesce(NullIf(Trim(Concat(F(f"{path}__first_name"), Value(" "), F(f"{path}__last_name"),
                                       output_field=CharField())), Value("")), F(f"{path}__email"))


def _choices_of(model_choices):
    return lambda: [(str(v), str(label)) for v, label in model_choices]


def _records(model_name, tree=False):
    def options():
        from . import models

        model = getattr(models, model_name)
        if tree:
            ordered = models.tree_order(model, model.objects.all())
            return [(str(o.pk), " " * (4 * o.tree_depth) + ("↳ " if o.tree_depth else "") + o.name)
                    for o in ordered]
        return [(str(o.pk), str(o)) for o in model.objects.order_by("name")]
    return options


def _users():
    from tenants.users import account_users

    return [(str(u.pk), u.get_full_name() or u.email) for u in account_users(active_only=False).order_by(
        "first_name", "last_name", "email")]


def _report_fields(p: str, today: date) -> list[Field]:
    """The report's fields; `p` is the path to the report ('' or 'report__')."""
    from .models import AccountingPeriod, ExpenseLine, ExpenseReport, ExpenseTransactionType  # noqa: F401

    pk = "report_id" if p else "pk"
    total = Subquery(
        ExpenseLine.objects.filter(report=OuterRef(pk)).values("report").annotate(
            t=Sum(ExpressionWrapper(F("amount") * F("exchange_rate"), output_field=MONEY))).values("t"),
        output_field=MONEY)
    number = Coalesce(NullIf(F(f"{p}document_number"), Value("")), NullIf(F(f"{p}ns_tran_id"), Value("")),
                      Concat(Value("ER-"), Case(When(**{f"{pk}__gte": 100000}, then=Cast(pk, CharField())),
                                                default=LPad(Cast(pk, CharField()), 5, Value("0")),
                                                output_field=CharField())), output_field=CharField())
    aging = Case(
        When(**{f"{p}paid_date__isnull": True}, then=Value(None)),
        When(**{f"{p}paid_date__gte": today - timedelta(days=30)}, then=Value(AGING_BUCKETS[0])),
        When(**{f"{p}paid_date__gte": today - timedelta(days=60)}, then=Value(AGING_BUCKETS[1])),
        When(**{f"{p}paid_date__gte": today - timedelta(days=90)}, then=Value(AGING_BUCKETS[2])),
        default=Value(AGING_BUCKETS[3]), output_field=CharField())
    S = ExpenseReport.Status
    seg = [("subsidiary", "Subsidiary", "Subsidiary"), ("department", "Department", "Department"),
           ("ns_class", "Class", "NsClass"), ("location", "Location", "Location")]
    fields = [
        Field("number", "Number", "text", lambda: number),
        Field("tran_date", "Date", "date", lambda: F(f"{p}tran_date")),
        Field("purpose", "Purpose", "text", lambda: F(f"{p}purpose")),
        Field("employee", "Employee", "list", lambda: F(f"{p}employee"), lambda: F(f"{p}employee__name"),
              choices=_records("Employee")),
        Field("entered_by", "Entered by", "list", lambda: F(f"{p}entered_by"), lambda: _user_name(f"{p}entered_by"),
              choices=_users),
        *[Field(key, label, "tree", (lambda k=key: F(f"{p}{k}")), (lambda k=key: F(f"{p}{k}__name")),
                choices=_records(model, tree=True)) for key, label, model in seg],
        Field("currency", "Currency", "list", lambda: F(f"{p}subsidiary__currency"),
              lambda: F(f"{p}subsidiary__currency__symbol"), choices=_records("Currency")),
        Field("transaction_type", "Transaction type", "list", lambda: F(f"{p}transaction_type"),
              lambda: F(f"{p}transaction_type__name"), choices=_records("ExpenseTransactionType")),
        Field("type_kind", "Type kind", "list", lambda: F(f"{p}transaction_type__kind"),
              choices=_choices_of(ExpenseTransactionType.Kind.choices)),
        Field("is_settlement", "Settlement", "bool", lambda: F(f"{p}is_settlement")),
        Field("status", "Status", "list", lambda: F(f"{p}status"), choices=_choices_of(S.choices)),
        Field("total", "Total", "money", lambda: Coalesce(total, Value(Decimal("0")), output_field=MONEY)),
        Field("submitted_at", "Date submitted", "date", lambda: TruncDate(F(f"{p}submitted_at"))),
        Field("approved_by", "Approved by", "list", lambda: F(f"{p}approved_by"),
              lambda: _user_name(f"{p}approved_by"), choices=_users),
        Field("approved_at", "Date approved", "date", lambda: TruncDate(F(f"{p}approved_at"))),
        Field("pending_with", "Pending with", "computed",
              compute=lambda row, report, today: ", ".join(_pending_with(report)) if report else ""),
        Field("paid_date", "Date paid", "date", lambda: F(f"{p}paid_date")),
        Field("days_since_paid", "Days since paid", "days", lambda: F(f"{p}paid_date"),
              sort=lambda: F(f"{p}paid_date")),
        Field("aging", "Aging", "list", lambda: aging, choices=lambda: [(b, b) for b in AGING_BUCKETS],
              sort=lambda: F(f"{p}paid_date")),
        Field("payment_reference", "Payment reference", "text", lambda: F(f"{p}payment_reference")),
        Field("settlement_status", "Settlement status", "list", lambda: F(f"{p}settlement__status"),
              choices=_choices_of(S.choices)),
        Field("sync_status", "NetSuite sync status", "list", lambda: F(f"{p}sync_status"),
              choices=_choices_of(ExpenseReport.SyncStatus.choices)),
        Field("ns_tran_id", "NetSuite number", "text", lambda: F(f"{p}ns_tran_id")),
        Field("last_sync_error", "NetSuite error", "text", lambda: F(f"{p}last_sync_error")),
        Field("sync_attempts", "Posting attempts", "number", lambda: F(f"{p}sync_attempts")),
        Field("rejection_reason", "Rejection reason", "text", lambda: F(f"{p}rejection_reason")),
    ]
    return fields + _custom_fields("header", f"{p}custom_values", "Report custom fields")


def _line_fields() -> list[Field]:
    base = ExpressionWrapper(F("amount") * F("exchange_rate"), output_field=MONEY)
    g = "Line"
    return [
        Field("line_date", "Expense date", "date", lambda: F("expense_date"), group=g),
        Field("category", "Category", "list", lambda: F("category"), lambda: F("category__name"),
              choices=_records("ExpenseCategory"), group=g),
        Field("line_currency", "Line currency", "list", lambda: F("currency"), lambda: F("currency__symbol"),
              choices=_records("Currency"), group=g),
        Field("amount", "Amount (line currency)", "money", lambda: F("amount"), group=g),
        Field("exchange_rate", "Exchange rate", "number", lambda: F("exchange_rate"), group=g),
        Field("base_amount", "Amount", "money", lambda: base, group=g),
        Field("memo", "Memo", "text", lambda: F("memo"), group=g),
        Field("allowance_rate", "Mileage / per diem", "list", lambda: F("allowance_rate"),
              lambda: F("allowance_rate__name"), choices=_records("AllowanceRate"), group=g),
        Field("quantity", "Quantity (km / days)", "number", lambda: F("quantity"), group=g),
                Field("has_receipt", "Has receipt", "bool",
              lambda: Case(When(receipt="", then=Value(False)), default=Value(True)), group=g),
        *_custom_fields("line", "custom_values", "Line custom fields"),
    ]


def _custom_fields(scope, path, group) -> list[Field]:
    from . import custom_fields as cf
    from .models import CustomField

    result = []
    for f in cf.definitions(scope, active_only=False):
        text = KeyTextTransform(f.key, path)
        key = f"cf_{scope}_{f.key}"
        if f.field_type in (CustomField.Type.LIST, CustomField.Type.NETSUITE_LIST):
            opts = [(o.value, o.label) for o in f.options.all()]
            # stored as {"id", "label"} (custom_fields.to_storage); a bare value is accepted too
            from django.db.models.fields.json import KeyTransform

            value = Coalesce(KeyTextTransform("id", KeyTransform(f.key, path)), Cast(text, CharField()),
                             output_field=CharField())
            result.append(Field(key, f.label, "list", (lambda v=value: v), choices=(lambda o=opts: o), group=group))
        elif f.field_type == CustomField.Type.NUMBER:
            result.append(Field(key, f.label, "number",
                                (lambda t=text: Cast(NullIf(t, Value("")), DecimalField(max_digits=20, decimal_places=4))),
                                group=group))
        elif f.field_type == CustomField.Type.DATE:
            result.append(Field(key, f.label, "date", (lambda t=text: Cast(NullIf(t, Value("")), _DateField())),
                                group=group))
        elif f.field_type == CustomField.Type.CHECKBOX:
            result.append(Field(key, f.label, "bool",
                                (lambda k=f"{path}__{f.key}": Case(When(**{k: True}, then=Value(True)),
                                                                   default=Value(False))), group=group))
        else:
            result.append(Field(key, f.label, "text", (lambda t=text: Coalesce(t, Value(""))), group=group))
    return result


def _DateField():
    from django.db.models import DateField
    return DateField()


def fields_for(search_type: str, today: date | None = None) -> dict[str, Field]:
    """{key: Field} for a search type, in picker order."""
    today = today or timezone.localdate()
    if search_type == "line":
        fields = _line_fields() + _report_fields("report__", today)
    else:
        fields = _report_fields("", today)
    return {f.key: f for f in fields}


def _pending_with(report):
    from . import services

    return services.pending_with(report)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def clean_definition(search_type, criteria, columns, sort) -> tuple[list, list, list]:
    """Check and normalise a definition; raises ValidationError with readable messages."""
    fields = fields_for(search_type)
    errors = []
    clean_criteria = []
    for n, c in enumerate(criteria or [], start=1):
        f = fields.get(c.get("field"))
        op = c.get("op")
        if f is None:
            errors.append(f"Criteria row {n}: choose a field.")
            continue
        if not f.filterable or op not in dict(OPS[f.kind]):
            errors.append(f"Criteria row {n} ({f.label}): choose a valid condition.")
            continue
        value = c.get("value")
        try:
            value = _clean_value(f, op, value)
        except ValueError as exc:
            errors.append(f"Criteria row {n} ({f.label}): {exc}")
            continue
        clean_criteria.append({"field": f.key, "op": op, "value": value})
    clean_columns = []
    for n, c in enumerate(columns or [], start=1):
        f = fields.get(c.get("field"))
        if f is None:
            errors.append(f"Results row {n}: choose a field.")
            continue
        summary = c.get("summary") or ""
        if summary and summary not in dict(SUMMARIES):
            errors.append(f"Results row {n}: choose a valid summary.")
            continue
        if summary in ("sum", "avg") and f.kind not in ("number", "money", "days"):
            errors.append(f"Results row {n} ({f.label}): {dict(SUMMARIES)[summary]} needs a number field.")
            continue
        clean_columns.append({"field": f.key, "label": (c.get("label") or "").strip()[:80], "summary": summary})
    if not clean_columns:
        errors.append("Add at least one result column.")
    if any(c["summary"] for c in clean_columns) and not all(c["summary"] for c in clean_columns):
        errors.append("In a summary search every result column needs a summary type (Group, Count, Sum…).")
    clean_sort = []
    for s in (sort or [])[:2]:
        f = fields.get(s.get("field"))
        if f is None:
            continue
        if not f.sortable:
            errors.append(f"{f.label} cannot be used for sorting.")
            continue
        clean_sort.append({"field": f.key, "desc": bool(s.get("desc"))})
    if errors:
        raise ValidationError(errors)
    return clean_criteria, clean_columns, clean_sort


def _clean_value(f: Field, op, value):
    if op in ("empty", "not_empty", "true", "false"):
        return None
    if op == "relative":
        if value not in dict(RELATIVE_DATES):
            raise ValueError("choose a period.")
        return value
    if op in ("any_of", "none_of", "any_of_tree"):
        values = [str(v) for v in (value if isinstance(value, list) else [value]) if str(v).strip()]
        if not values:
            raise ValueError("choose at least one value.")
        return values
    pair = op in ("between", "within")
    raw = value if pair else [value]
    if not isinstance(raw, list) or len(raw) != (2 if pair else 1):
        raise ValueError("enter both values." if pair else "enter a value.")
    out = []
    for v in raw:
        v = "" if v is None else str(v).strip()
        if not v:
            raise ValueError("enter a value.")
        if f.kind == "date":
            try:
                date.fromisoformat(v)
            except ValueError:
                raise ValueError(f"{v} is not a date (YYYY-MM-DD).") from None
        elif f.kind in ("number", "money", "days"):
            try:
                Decimal(v)
            except Exception:
                raise ValueError(f"{v} is not a number.") from None
        out.append(v)
    return out if pair else out[0]


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
def relative_range(code, today):
    if code == "today":
        return today, today
    if code == "yesterday":
        d = today - timedelta(days=1)
        return d, d
    if code in ("this_week", "last_week"):
        start = today - timedelta(days=today.weekday()) - (timedelta(days=7) if code == "last_week" else timedelta())
        return start, start + timedelta(days=6)
    if code == "this_month":
        start = today.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if code == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if code == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if code == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    days = {"last_7_days": 7, "last_30_days": 30, "last_90_days": 90}[code]
    return today - timedelta(days=days - 1), today


def _condition(f: Field, alias, op, value, today):
    if op == "empty":
        return Q(**{f"{alias}__isnull": True}) | (Q(**{alias: ""}) if f.kind == "text" else Q(pk__in=[]))
    if op == "not_empty":
        q = Q(**{f"{alias}__isnull": False})
        return q & ~Q(**{alias: ""}) if f.kind == "text" else q
    if op == "true":
        return Q(**{alias: True})
    if op == "false":
        return Q(**{alias: False}) | Q(**{f"{alias}__isnull": True})
    if f.kind == "text":
        lookup = {"contains": "icontains", "is": "iexact", "starts": "istartswith"}[op]
        return Q(**{f"{alias}__{lookup}": value})
    if f.kind == "days":   # days since a date: compare the date the other way round
        def before(n):
            return today - timedelta(days=int(Decimal(n)))
        if op == "between":
            lo, hi = sorted(int(Decimal(v)) for v in value)
            return Q(**{f"{alias}__gte": today - timedelta(days=hi), f"{alias}__lte": today - timedelta(days=lo)})
        return Q(**{{"eq": alias, "gt": f"{alias}__lt", "gte": f"{alias}__lte", "lt": f"{alias}__gt",
                     "lte": f"{alias}__gte"}[op]: before(value)})
    if f.kind in ("number", "money"):
        if op == "between":
            lo, hi = sorted(Decimal(v) for v in value)
            return Q(**{f"{alias}__gte": lo, f"{alias}__lte": hi})
        if op == "ne":
            return ~Q(**{alias: Decimal(value)})
        return Q(**{(alias if op == "eq" else f"{alias}__{op}"): Decimal(value)})
    if f.kind == "date":
        if op == "relative":
            lo, hi = relative_range(value, today)
        elif op == "within":
            lo, hi = sorted(date.fromisoformat(v) for v in value)
        else:
            d = date.fromisoformat(value)
            lookup = {"on": "", "before": "__lt", "after": "__gt", "on_or_before": "__lte",
                      "on_or_after": "__gte"}[op]
            return Q(**{f"{alias}{lookup}": d})
        return Q(**{f"{alias}__gte": lo, f"{alias}__lte": hi})
    # list / tree
    values = list(value)
    if op == "any_of_tree":
        values = _with_children(f, values)
    if op == "none_of":   # like NetSuite: "none of" also matches empty values
        return ~Q(**{f"{alias}__in": values}) | Q(**{f"{alias}__isnull": True})
    return Q(**{f"{alias}__in": values})


def _with_children(f, values):
    from . import models

    model = {"subsidiary": models.Subsidiary, "department": models.Department, "ns_class": models.NsClass,
             "location": models.Location}[f.key]
    ids = {int(v) for v in values if str(v).isdigit()}
    children = {}
    for pk, parent_id in model.objects.values_list("pk", "parent_id"):
        children.setdefault(parent_id, []).append(pk)
    seen, frontier = set(ids), set(ids)
    while frontier:
        frontier = {c for x in frontier for c in children.get(x, []) if c not in seen}
        seen |= frontier
    return sorted(seen)


def base_queryset(search_type, user):
    from . import services
    from .models import ExpenseLine

    from .models import ExpenseReport

    visible = services.visible_reports(user).values("pk")   # a subquery: no duplicate rows from joins
    if search_type == "line":
        return ExpenseLine.objects.filter(report__in=visible)
    return ExpenseReport.objects.filter(pk__in=visible)


def filtered(search, user, today=None):
    """The search type's rows that match the criteria and the user may see."""
    today = today or timezone.localdate()
    fields = fields_for(search.search_type, today)
    qs = base_queryset(search.search_type, user)
    for n, c in enumerate(search.criteria):
        f = fields.get(c["field"])
        if f is None or not f.filterable:
            continue
        alias = f"crit_{n}"
        qs = qs.alias(**{alias: f.filter()}).filter(_condition(f, alias, c["op"], c.get("value"), today))
    return qs, fields


@dataclass
class Column:
    key: str
    label: str
    kind: str
    summary: str = ""

    @property
    def numeric(self):
        return self.kind in ("number", "money", "days") or self.summary == "count"


@dataclass
class Result:
    columns: list
    rows: list                       # [{"pk": report id or None, "values": [...]}]
    total: list | None = None        # summary: the total row
    count: int = 0
    truncated: bool = False
    page: object = None


def run(search, user, page=1, today=None) -> Result:
    today = today or timezone.localdate()
    qs, fields = filtered(search, user, today)
    cols = [fields[c["field"]] for c in search.columns if c["field"] in fields]
    specs = [c for c in search.columns if c["field"] in fields]
    columns = [Column(f.key, s.get("label") or f.label, f.kind, s.get("summary", "")) for f, s in zip(cols, specs)]
    needed = {}
    for f in cols:
        for key in (f.needs or ()):
            needed[key] = fields[key]
        if f.kind != "computed":
            needed[f.key] = f
    exprs = {f"v_{k}": (f.value_expr() if f.kind != "days" else f.filter()) for k, f in needed.items()}
    link = "report_id" if search.search_type == "line" else "pk"
    want_reports = any(f.kind == "computed" for f in cols)

    if any(c.summary for c in columns):
        rows = list(qs.values(link, **exprs)[:SUMMARY_LIMIT + 1])
        truncated = len(rows) > SUMMARY_LIMIT
        rows = rows[:SUMMARY_LIMIT]
        reports = _reports_for(rows, link) if want_reports else {}
        values = [[_value(f, r, reports.get(r[link]), today) for f in cols] for r in rows]
        grouped, total = _summarise(columns, values)
        grouped = _sort_summary(grouped, columns, search.sort)
        return Result(columns, [{"pk": None, "values": v} for v in grouped], total, len(grouped), truncated)

    ordering = []
    for s in search.sort:
        f = fields.get(s["field"])
        if f is None or not f.sortable:
            continue
        expr = (f.sort or f.value_expr)()
        desc = s["desc"] if f.kind != "days" else not s["desc"]   # more days = an earlier date
        ordering.append(expr.desc(nulls_last=True) if desc else expr.asc(nulls_last=True))
    ordering.append(F(link).desc())
    from django.core.paginator import Paginator

    paginator = Paginator(qs.values(link, **exprs).order_by(*ordering), PAGE_SIZE)
    page_obj = paginator.get_page(page)
    rows = list(page_obj.object_list)
    reports = _reports_for(rows, link) if want_reports else {}
    out = [{"pk": r[link], "values": [_value(f, r, reports.get(r[link]), today) for f in cols]} for r in rows]
    return Result(columns, out, None, paginator.count, False, page_obj)


def _reports_for(rows, link):
    from .models import ExpenseReport

    ids = {r[link] for r in rows}
    return ExpenseReport.objects.for_lists().in_bulk(ids)


def _value(f: Field, row, report, today):
    if f.kind == "computed":
        return f.compute(row, report, today)
    v = row.get(f"v_{f.key}")
    if f.kind == "money" and v is not None:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    if f.kind == "days":
        return (today - v).days if v else None
    if f.kind == "list" and f.choices and v is not None and f.key in _LABELLED:
        return _LABELLED[f.key](f).get(str(v), v)
    if f.key.startswith("cf_") and f.kind == "list" and v is not None:
        return dict(f.choices()).get(str(v), v)
    return v


# Fields stored as codes, shown with their labels
_LABELLED = {key: (lambda f: dict(f.choices())) for key in
             ("type_kind", "status", "settlement_status", "sync_status")}


def _summarise(columns, values):
    groups = {}
    order = []
    group_idx = [i for i, c in enumerate(columns) if c.summary == "group"]
    for row in values:
        key = tuple(row[i] for i in group_idx)
        if key not in groups:
            groups[key] = [[] for _ in columns]
            order.append(key)
        for i, v in enumerate(row):
            groups[key][i].append(v)
    out = []
    totals = [[] for _ in columns]
    for key in order:
        cells = []
        for i, c in enumerate(columns):
            vals = groups[key][i]
            cells.append(vals[0] if c.summary == "group" else _aggregate(c.summary, vals))
            if c.summary != "group":
                totals[i].extend(v for v in vals if v is not None)
        out.append(cells)
    total = [("Total" if i == (group_idx[0] if group_idx else -1) else
              (_aggregate(c.summary, totals[i]) if c.summary in ("count", "sum") else None))
             for i, c in enumerate(columns)] if out else None
    if total is not None and not group_idx:
        total = None   # one row only: it already is the total
    return out, total


def _aggregate(kind, vals):
    present = [v for v in vals if v not in (None, "")]
    if kind == "count":
        return len(present)
    if not present:
        return None
    if kind == "sum":
        return sum(Decimal(str(v)) for v in present)
    if kind == "avg":
        return (sum(Decimal(str(v)) for v in present) / len(present)).quantize(Decimal("0.01"))
    if kind == "min":
        return min(present)
    if kind == "max":
        return max(present)
    return None


def _sort_summary(rows, columns, sort):
    keys = [(i, s["desc"]) for s in reversed(sort or []) for i, c in enumerate(columns) if c.key == s["field"]]
    if not keys:
        keys = [(i, False) for i, c in reversed(list(enumerate(columns))) if c.summary == "group"]
    for i, desc in keys:
        rows.sort(key=lambda r: (r[i] is None, r[i] if r[i] is not None else ""), reverse=desc)
    return rows


# ---------------------------------------------------------------------------
# Display and export
# ---------------------------------------------------------------------------
def display(value, column: Column) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, date):
        return formats.date_format(value, "d M Y")
    if column.kind == "money" and column.summary != "count" and isinstance(value, (Decimal, int, float)):
        return f"{Decimal(str(value)):,.2f}"
    if isinstance(value, Decimal):
        return f"{value.normalize():,f}" if value == value.to_integral() else f"{value:,}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def to_csv(search, user) -> str:
    """Every row (all pages) as CSV; summaries include their total row."""
    out = io.StringIO()
    writer = csv.writer(out)
    first = run(search, user, page=1)
    writer.writerow([c.label for c in first.columns])

    def raw(v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "Yes" if v else "No"
        if isinstance(v, date):
            return v.isoformat()
        return v

    if first.page is None:
        for row in first.rows:
            writer.writerow([raw(v) for v in row["values"]])
        if first.total:
            writer.writerow([raw(v) for v in first.total])
        return out.getvalue()
    result = first
    while True:
        for row in result.rows:
            writer.writerow([raw(v) for v in row["values"]])
        if not result.page.has_next():
            break
        result = run(search, user, page=result.page.next_page_number())
    return out.getvalue()


def describe_criteria(search) -> list[str]:
    """Readable criteria, e.g. 'Status any of Paid', for the results page."""
    fields = fields_for(search.search_type)
    out = []
    for c in search.criteria:
        f = fields.get(c["field"])
        if f is None:
            continue
        op = dict(OPS[f.kind]).get(c["op"], c["op"])
        v = c.get("value")
        if c["op"] == "relative":
            v = dict(RELATIVE_DATES).get(v, v)
        elif isinstance(v, list) and f.choices and c["op"] in ("any_of", "none_of", "any_of_tree"):
            labels = dict(f.choices())
            v = ", ".join(labels.get(x, x).strip(" ↳ ") for x in v)
        elif isinstance(v, list):
            v = " and ".join(v)
        out.append(" ".join(x for x in (f.label, op, str(v) if v not in (None, "") else "") if x))
    return out


# ---------------------------------------------------------------------------
# Who may run and change searches
# ---------------------------------------------------------------------------
def available(user):
    from tenants.context import get_current_role

    from .models import SavedSearch

    qs = SavedSearch.objects.prefetch_related("roles")
    if user.has_perm("expenses.change_savedsearch"):
        return qs
    cond = Q(audience=SavedSearch.Audience.EVERYONE) | Q(owner=user)
    role = get_current_role(user)
    if role and str(role).isdigit():
        cond |= Q(audience=SavedSearch.Audience.ROLES, roles__id=int(role))
    return qs.filter(cond).distinct()


def can_change(user, search) -> bool:
    return user.has_perm("expenses.change_savedsearch") or (
        search.owner_id == user.pk and user.has_perm("expenses.add_savedsearch"))


def editor_metadata(search_type_choices) -> dict:
    """Fields, conditions and choices per search type, for the editor's script."""
    meta = {"ops": {k: v for k, v in OPS.items()}, "relative": RELATIVE_DATES, "summaries": SUMMARIES,
            "types": {}}
    for st, _ in search_type_choices:
        meta["types"][st] = [{"key": f.key, "label": f.label, "kind": f.kind, "group": f.group,
                              "filterable": f.filterable, "sortable": f.sortable,
                              "choices": f.choices() if f.choices else None}
                             for f in fields_for(st).values()]
    return meta


# ---------------------------------------------------------------------------
# Ready-made searches (every account starts with these; they can be changed)
# ---------------------------------------------------------------------------
READY_MADE = [
    {"key": "pending-approval-by-approver", "name": "Pending approval by approver", "search_type": "report",
     "description": "Reports waiting for approval, counted per approver.",
     "criteria": [{"field": "status", "op": "any_of", "value": ["pending_approval"]}],
     "columns": [{"field": "pending_with", "label": "Approver", "summary": "group"},
                 {"field": "currency", "label": "", "summary": "group"},
                 {"field": "number", "label": "Reports", "summary": "count"},
                 {"field": "total", "label": "Total", "summary": "sum"},
                 {"field": "submitted_at", "label": "Oldest submitted", "summary": "min"}],
     "sort": [{"field": "number", "desc": True}]},
    {"key": "spending-by-department-this-month", "name": "Spending by department this month",
     "search_type": "report", "description": "Approved and paid reports dated this month, per department.",
     "criteria": [{"field": "tran_date", "op": "relative", "value": "this_month"},
                  {"field": "status", "op": "any_of", "value": ["approved", "paid"]}],
     "columns": [{"field": "department", "label": "", "summary": "group"},
                 {"field": "currency", "label": "", "summary": "group"},
                 {"field": "number", "label": "Reports", "summary": "count"},
                 {"field": "total", "label": "Total", "summary": "sum"}],
     "sort": [{"field": "department", "desc": False}]},
    {"key": "failed-netsuite-postings", "name": "Failed NetSuite postings", "search_type": "report",
     "description": "Approved reports that could not be posted to NetSuite.",
     "criteria": [{"field": "sync_status", "op": "any_of", "value": ["failed"]}],
     "columns": [{"field": "number", "label": "", "summary": ""},
                 {"field": "employee", "label": "", "summary": ""},
                 {"field": "tran_date", "label": "", "summary": ""},
                 {"field": "total", "label": "", "summary": ""},
                 {"field": "currency", "label": "", "summary": ""},
                 {"field": "sync_attempts", "label": "Attempts", "summary": ""},
                 {"field": "last_sync_error", "label": "", "summary": ""}],
     "sort": [{"field": "tran_date", "desc": False}]},
    {"key": "cash-advance-aging", "name": "Cash Advance Aging", "search_type": "report",
     "description": "Paid Cash Advances not yet settled (no settlement, or one not approved yet), "
                    "by days since payment.",
     "criteria": [{"field": "type_kind", "op": "any_of", "value": ["cash_advance"]},
                  {"field": "is_settlement", "op": "false", "value": None},
                  {"field": "status", "op": "any_of", "value": ["paid"]},
                  {"field": "settlement_status", "op": "none_of", "value": ["approved", "paid"]}],
     "columns": [{"field": "number", "label": "", "summary": ""},
                 {"field": "employee", "label": "", "summary": ""},
                 {"field": "department", "label": "", "summary": ""},
                 {"field": "paid_date", "label": "", "summary": ""},
                 {"field": "days_since_paid", "label": "Days outstanding", "summary": ""},
                 {"field": "aging", "label": "", "summary": ""},
                 {"field": "total", "label": "Advance", "summary": ""},
                 {"field": "currency", "label": "", "summary": ""},
                 {"field": "settlement_status", "label": "", "summary": ""}],
     "sort": [{"field": "days_since_paid", "desc": True}]},
]


def ensure_ready_made(model=None):
    """Create the ready-made searches the active account does not have yet (never overwrites)."""
    from tenants.context import require_tenant

    from .models import SavedSearch

    model = model or SavedSearch
    tenant = require_tenant()
    have = set(model.objects.values_list("ready_made_key", flat=True))
    names = set(model.objects.values_list("name", flat=True))
    for d in READY_MADE:
        if d["key"] in have or d["name"] in names:
            continue
        model.objects.create(tenant=tenant, name=d["name"], search_type=d["search_type"],
                             description=d["description"], criteria=d["criteria"], columns=d["columns"],
                             sort=d["sort"], audience="everyone", ready_made_key=d["key"])
