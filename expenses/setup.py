"""
Portal Setup: the pages administrators use instead of the Django admin.

Each Section describes one model: what the list shows, the form used to edit
it, and whether records can be added or deleted (NetSuite data is read-only).
Access follows Django model permissions:

* a Setup menu item is shown when the user has *any* permission on its model
  (view, add, change or delete); the Setup group is shown when any item is;
* the list needs any of those permissions, saving needs change (or add for a
  new record), deleting needs delete. With view only, the form is read-only.

The Django admin stays available at /admin/ as a fallback.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from django.utils.translation import gettext as _
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db.models import Count, Q
from django.urls import reverse

from tenants.features import enabled
from tenants.models import Membership, NetSuiteConnection, TenantRole
from tenants.users import account_users

from .forms import StyledFieldsMixin
from .models import (
    CustomField, CustomFieldOption,
    AccountingPeriod, ApprovalDelegation, ApprovalGroup, ApprovalRule, ApprovalRuleStep, ApproverType,
    AdvancePolicy, AllowanceRate, Budget, CardTransaction, CategoryLimit, CorporateCard, Currency, CurrencyRate, Department, DocumentNumbering, Employee, ExpenseCategory,
    ExpenseTransactionType, IntegrationLog, Location, NetSuiteDocPrefix, NsClass, Subsidiary,
)
from . import numbering

User = get_user_model()
ACTIONS = ("view", "add", "change", "delete")


def perm(model, action):
    return f"{model._meta.app_label}.{action}_{model._meta.model_name}"


def has_any_perm(user, model) -> bool:
    return any(user.has_perm(perm(model, a)) for a in ACTIONS)


# ---------------------------------------------------------------------------
# Form helpers
# ---------------------------------------------------------------------------
class SetupForm(StyledFieldsMixin, forms.ModelForm):
    """Base form: Tailwind classes, checkbox lists for many-to-many fields, request aware."""

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)
        for name, f in self.fields.items():
            if isinstance(f, forms.ModelMultipleChoiceField):
                f.widget = forms.CheckboxSelectMultiple(choices=f.choices)
        self._style()
        for f in self.fields.values():
            if isinstance(f.widget, forms.CheckboxSelectMultiple):
                f.widget.attrs["class"] = "size-4 rounded border-slate-300"

    def make_read_only(self):
        for f in self.fields.values():
            f.disabled = True

    # Fields of optional features (Setup → Enable features): removed while the feature is off; the record
    # keeps its stored value, which applies again when the feature is turned back on.
    FEATURE_FIELDS = {
        "departments": ("department", "departments", "restrict_department"),
        "classes": ("ns_class", "classes", "restrict_class"),
        "locations": ("location", "locations", "restrict_location"),
        "expense_delegates": ("expense_delegates",),
    }

    def hide_disabled_features(self):
        for key, names in self.FEATURE_FIELDS.items():
            if not enabled(key):
                for name in names:
                    self.fields.pop(name, None)


def _active(model):
    return model.objects.filter(is_active=True).order_by("name")


def _user_checklist_label(u):
    """Two lines in checklists: name, then e-mail (muted)."""
    from django.utils.html import format_html

    name = u.get_full_name() or u.email or u.username
    return format_html('<span class="checklist-name">{}</span><span class="checklist-meta">{}</span>',
                       name, u.email if u.email and u.email != name else "")


def _user_label(u):
    name = u.get_full_name()
    if not name:
        return u.email or u.username
    return f"{name} ({u.email})" if u.email else name


def tree_choices(field, model):
    """Active records of a segment in hierarchy order, children indented (checklists and selects)."""
    from django.db.models import Case, IntegerField, When
    from django.utils.html import format_html

    from .models import tree_order

    ordered = tree_order(model, _active(model))
    depth = {o.pk: o.tree_depth for o in ordered}
    field.queryset = model.objects.filter(pk__in=depth).order_by(
        Case(*[When(pk=o.pk, then=n) for n, o in enumerate(ordered)], output_field=IntegerField()))

    checklist = isinstance(field.widget, forms.CheckboxSelectMultiple)

    def label(obj):
        level = depth.get(obj.pk, 0)
        if not level:
            return obj.name
        if not checklist:   # a dropdown option is plain text: indent with non-breaking spaces
            return "\u00a0" * (4 * level - 2) + "↳ " + obj.name
        return format_html('<span class="inline-flex items-center gap-1.5" style="padding-left: {}px">'
                           '<i class="bi bi-arrow-return-right text-xs text-slate-400" aria-hidden="true"></i>{}'
                           '</span>', (level - 1) * 20, obj.name)

    field.label_from_instance = label
    field.tree = checklist     # one column in the checklist, so children sit under their parent


class CustomConditionsMixin:
    """Header custom field conditions (custom_conditions) as extra fields, after the built-in ones."""

    def add_custom_conditions(self):
        from . import custom_fields as cf

        cf.add_condition_fields(self, self.instance.custom_conditions)
        for f in self.fields.values():
            if getattr(f, "custom_condition", False) and isinstance(f.widget, forms.Select):
                f.widget.attrs["class"] = "select"
            elif getattr(f, "custom_condition", False) and isinstance(f.widget, forms.TextInput):
                f.widget.attrs["class"] = "input"

    def save(self, commit=True):
        from . import custom_fields as cf

        self.instance.custom_conditions = cf.collect_conditions(self.cleaned_data)
        return super().save(commit)


class CategoryLimitForm(CustomConditionsMixin, SetupForm):
    class Meta:
        model = CategoryLimit
        fields = ["category", "currency", "max_amount", "blocking", "departments", "classes", "locations"]
        labels = {"max_amount": "Maximum per line"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["currency"].queryset = _active(Currency)
        for name, model in (("departments", Department), ("classes", NsClass), ("locations", Location)):
            tree_choices(self.fields[name], model)
        self.add_custom_conditions()


class BudgetForm(SetupForm):
    class Meta:
        model = Budget
        fields = ["name", "is_active", "year", "period", "amount", "currency", "subsidiary", "department",
                  "ns_class", "location", "category", "blocking"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        from django.utils import timezone

        self.fields["year"].initial = self.fields["year"].initial or timezone.localdate().year
        self.fields["currency"].queryset = _active(Currency)
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["category"].empty_label = "Any"
        for name, model in (("subsidiary", Subsidiary), ("department", Department), ("ns_class", NsClass),
                            ("location", Location)):
            tree_choices(self.fields[name], model)
            self.fields[name].empty_label = "Any"
            self.fields[name].help_text = "Includes its children. Empty: all."


class CorporateCardForm(SetupForm):
    class Meta:
        model = CorporateCard
        fields = ["employee", "name", "last4", "is_active"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["employee"].queryset = Employee.objects.filter(is_active=True).select_related(
            "subsidiary").order_by("name")
        self.fields["employee"].label_from_instance = lambda e: f"{e.name} – {e.subsidiary or ''}"


class CardTransactionForm(SetupForm):
    class Meta:
        model = CardTransaction
        fields = ["card", "excluded"]
        help_texts = {"card": "The card holder gets the transaction to add to a report."}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["card"].queryset = CorporateCard.objects.select_related("employee")
        self.fields["card"].label_from_instance = lambda c: f"{c} – {c.employee.name}"
        if self.instance.line_id:          # already on a report: remove the line from the report first
            for f in self.fields.values():
                f.disabled = True
                f.help_text = "On a report: remove the line from the report to change this."

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.employee = obj.card.employee if obj.card_id else None
        if commit:
            obj.save()
        return obj


class ApprovalGroupForm(SetupForm):
    class Meta:
        model = ApprovalGroup
        fields = ["name", "description", "is_finance", "members"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        members = self.fields["members"]
        members.queryset = account_users().order_by("first_name", "last_name", "email")
        members.label_from_instance = _user_checklist_label


class ExpenseCategoryForm(SetupForm):
    class Meta:
        model = ExpenseCategory
        fields = ["requires_receipt"]
        help_texts = {"requires_receipt": "Lines in this category cannot be submitted without a receipt."}


class AllowanceRateForm(SetupForm):
    class Meta:
        model = AllowanceRate
        fields = ["kind", "name", "currency", "rate", "category", "is_active"]
        labels = {"rate": "Rate per km or per day"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["currency"].queryset = _active(Currency)
        self.fields["category"].queryset = _active(ExpenseCategory)

    def clean(self):
        data = super().clean()
        if data.get("kind") and data.get("name") and AllowanceRate.objects.exclude(pk=self.instance.pk).filter(
                kind=data["kind"], name__iexact=data["name"]).exists():
            self.add_error("name", "There is already a rate with this name.")
        return data


class AdvancePolicyForm(SetupForm):
    """One page per account; the outstanding limit has one box per active currency."""

    class Meta:
        model = AdvancePolicy
        fields = ["max_open", "settle_within_days", "blocking", "reminder_days"]
        widgets = {"reminder_days": forms.TextInput(attrs={"placeholder": "e.g. 30, 60, 90"})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        stored = self.instance.max_outstanding or {}
        self.currency_fields = []
        for currency in Currency.objects.filter(is_active=True).order_by("symbol"):
            name = f"max_outstanding_{currency.symbol}"
            self.fields[name] = forms.DecimalField(
                label=f"Maximum outstanding ({currency.symbol})", required=False, min_value=Decimal("0.01"),
                max_digits=16, decimal_places=2, initial=stored.get(currency.symbol),
                help_text=f"Per employee, for employees paid in {currency.symbol}. Empty: no limit.")
            self.currency_fields.append((name, currency.symbol))
        self._style()

    def clean_reminder_days(self):
        value = self.cleaned_data["reminder_days"].strip()
        parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
        if any(not p.isdigit() or int(p) == 0 for p in parts):
            raise forms.ValidationError("Enter whole numbers of days separated by commas, e.g. 30, 60, 90.")
        return ", ".join(str(d) for d in sorted({int(p) for p in parts}))

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.max_outstanding = {symbol: str(self.cleaned_data[name]) for name, symbol in self.currency_fields
                               if self.cleaned_data.get(name) is not None}
        if commit:
            obj.save()
        return obj


class DocumentNumberingForm(SetupForm):
    """One row per document type (created automatically); the type itself cannot change."""

    class Meta:
        model = DocumentNumbering
        fields = ["document_type", "enabled", "prefix", "suffix", "min_digits"]
        help_texts = {
            "prefix": "Text and parameters, e.g. ER/{subsidiary}/{yy}{mm}/",
            "suffix": "Text and parameters after the number, e.g. /{location}",
            "min_digits": "The number is padded with zeros to this length, e.g. 5 → 00001.",
        }

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["document_type"].disabled = True
        self.fields["document_type"].required = False
        for name in ("prefix", "suffix"):
            self.fields[name].widget.attrs.update({
                "data-numbering-template": "", "autocomplete": "off", "spellcheck": "false",
                "class": self.fields[name].widget.attrs.get("class", "") + " font-mono"})
        self.fields["min_digits"].widget.attrs.update({"min": 1, "max": 10, "data-numbering-digits": ""})


def prefix_form(model):
    """The edit form of a subsidiary/department/class/location: only its Document number prefix changes."""
    from_netsuite = issubclass(model, NetSuiteDocPrefix)
    shown = ["name", "parent", "currency"] if model is Subsidiary else ["name", "parent"]
    formats = ["date_format", "number_format"] if model is Subsidiary else []
    target, form_fields = model, [*shown, "doc_number_prefix", *formats]

    class Form(SetupForm):
        class Meta:
            model = target
            fields = form_fields

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            for name in shown:
                self.fields[name].disabled = True
                self.fields[name].required = False
                self.fields[name].help_text = "From NetSuite."
            param = "class" if model is NsClass else model._meta.model_name
            text = f"Used by {{{param}}} in Setup → Document numbering."
            if from_netsuite:
                ns = self.instance.ns_doc_number_prefix
                text += (f" NetSuite's Transaction Prefix: “{ns}”." if ns else
                         " NetSuite has no Transaction Prefix for it.")
                text += " Change it to override; enter NetSuite's value again to follow NetSuite."
            self.fields["doc_number_prefix"].help_text = text
            for name in formats:
                self.fields[name].help_text = (
                    "How dates and amounts are shown to people working in this subsidiary, and in e-mails "
                    "about its reports. Empty: each person's language decides.")

        def clean_doc_number_prefix(self):
            value = self.cleaned_data["doc_number_prefix"].strip()
            if "{" in value or "}" in value:
                raise forms.ValidationError("A prefix cannot contain curly braces.")
            return value

        def save(self, commit=True):
            obj = super().save(commit=False)
            if from_netsuite:
                obj.set_doc_number_prefix(self.cleaned_data["doc_number_prefix"])
            if commit:
                obj.save()
            return obj

    Form.__name__ = f"{model.__name__}PrefixForm"
    return Form


def _prefix_column(obj):
    value = obj.doc_number_prefix or "–"
    if getattr(obj, "doc_number_prefix_overridden", False):
        value += f" (NetSuite: {obj.ns_doc_number_prefix or 'none'})"
    return value


class EmployeeForm(SetupForm):
    class Meta:
        model = Employee
        fields = ["user", "expense_delegates"]
        labels = {"user": "Portal login"}
        help_texts = {"user": "Linked automatically by e-mail address when empty. Change it here if needed."}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["user"].queryset = account_users(active_only=False).order_by("email")
        self.fields["user"].label_from_instance = _user_label
        delegates = self.fields["expense_delegates"]
        delegates.queryset = account_users().exclude(pk=self.instance.user_id).order_by("first_name", "email")
        delegates.label_from_instance = _user_checklist_label


class DelegationAdminForm(SetupForm):
    class Meta:
        model = ApprovalDelegation
        fields = ["delegator", "delegate", "start_date", "end_date", "reason"]
        widgets = {"start_date": forms.DateInput(attrs={"type": "date"}),
                   "end_date": forms.DateInput(attrs={"type": "date"})}
        labels = {"delegator": "Approver who is away", "delegate": "Approves for them"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        users = account_users().order_by("first_name", "last_name", "email")
        for name in ("delegator", "delegate"):
            self.fields[name].queryset = users
            self.fields[name].label_from_instance = _user_label

    def clean(self):
        data = super().clean()
        if data.get("delegator") and data.get("delegator") == data.get("delegate"):
            self.add_error("delegate", "Choose someone other than the approver.")
        start, end = data.get("start_date"), data.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", "The end date must be on or after the start date.")
        return data


class ApprovalRuleForm(CustomConditionsMixin, SetupForm):
    class Meta:
        model = ApprovalRule
        fields = ["name", "priority", "is_active", "description", "subsidiary", "department", "ns_class",
                  "location", "transaction_type", "settlement", "min_amount", "max_amount"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}
        labels = {"min_amount": "Report total at least", "max_amount": "Report total at most"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for name, model in (("subsidiary", Subsidiary), ("department", Department), ("ns_class", NsClass),
                            ("location", Location)):
            tree_choices(self.fields[name], model)     # indented like NetSuite's hierarchy
            self.fields[name].empty_label = "Any"
        self.fields["transaction_type"].queryset = _active(ExpenseTransactionType)
        self.fields["transaction_type"].empty_label = "Any"
        self.add_custom_conditions()

    def clean(self):
        data = super().clean()
        lo, hi = data.get("min_amount"), data.get("max_amount")
        if lo is not None and hi is not None and hi < lo:
            self.add_error("max_amount", "Must be at least the minimum.")
        return data


class ApprovalRuleStepForm(SetupForm):
    def has_changed(self):
        # Every row on the page was added on purpose: a new step left on its defaults
        # (e.g. "Employee's supervisor", level 1) must still be saved, not skipped as unchanged.
        return True

    class Meta:
        model = ApprovalRuleStep
        fields = ["sequence", "approver_type", "user", "supervisor_level", "group", "min_amount"]
        labels = {"min_amount": "Only above"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["user"].queryset = account_users().order_by("first_name", "email")
        self.fields["user"].label_from_instance = _user_label
        self.fields["group"].queryset = ApprovalGroup.objects.all()
        self.fields["approver_type"].widget.attrs["data-approver-type"] = ""
        for name in ("user", "supervisor_level", "group"):
            self.fields[name].widget.attrs["data-for"] = {"user": ApproverType.PERSON,
                                                          "supervisor_level": ApproverType.SUPERVISOR,
                                                          "group": ApproverType.GROUP}[name]


StepFormSet = forms.inlineformset_factory(
    ApprovalRule, ApprovalRuleStep, form=ApprovalRuleStepForm, extra=0, min_num=1, validate_min=True,
    can_delete=True)


# --- users and roles (per account) -------------------------------------------
MANAGED_PERMISSION_APPS = ("expenses", "tenants")
HIDDEN_MODELS = {"historical", "idempotencykey", "reportapprovalstep", "tenant"}


def managed_permissions():
    """Permissions that make sense inside one account (shown in the role editor)."""
    qs = Permission.objects.filter(content_type__app_label__in=MANAGED_PERMISSION_APPS).select_related("content_type")
    return [p for p in qs.order_by("content_type__app_label", "content_type__model", "codename")
            if not any(p.content_type.model.startswith(h) for h in HIDDEN_MODELS)]


def grantable(user, permissions):
    """Permissions the user may hand out: those of their active role (administrators: all). No escalation."""
    if user.is_superuser:
        return list(permissions)
    own = user.get_all_permissions()
    return [p for p in permissions if f"{p.content_type.app_label}.{p.codename}" in own]


def is_account_admin(user):
    from tenants.context import get_current_role

    return user.is_superuser or get_current_role(user) == "admin"


class RoleForm(SetupForm):
    """A role is a named set of permissions within this account."""

    class Meta:
        model = TenantRole
        fields = ["name", "description", "permissions", "restriction", "restrict_department", "restrict_class",
                  "restrict_location"]
        widgets = {"restriction": forms.RadioSelect}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        allowed = grantable(self.request.user, managed_permissions()) if self.request else managed_permissions()
        self.allowed_ids = {p.pk for p in allowed}
        self.fields["permissions"].queryset = Permission.objects.filter(pk__in=self.allowed_ids)
        self.fields["permissions"].required = False
        self.permission_grid = _permission_grid(allowed)
        self.fields["restriction"].required = False   # not sent (e.g. API, older forms): keep the current one

    def clean_restriction(self):
        return self.cleaned_data.get("restriction") or self.instance.restriction

    def clean(self):
        from tenants.models import SEGMENT_RESTRICTIONS

        data = super().clean()
        if data.get("restriction") in SEGMENT_RESTRICTIONS and not any(
                data.get(f) for f in ("restrict_department", "restrict_class", "restrict_location")):
            self.add_error("restriction", "Tick at least one segment to restrict by (department, class or location).")
        return data

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if TenantRole.objects.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("This account already has a role with this name.")
        return name

    def selected_ids(self):
        if self.is_bound:
            return {int(v) for v in self.data.getlist(self.add_prefix("permissions")) if v.isdigit()}
        if self.instance.pk:
            return set(self.instance.permissions.values_list("pk", flat=True))
        return set()

    def save(self, commit=True):
        role = super().save(commit=False)
        role.save()
        # Keep permissions the editor cannot see (they may not hand them out, nor take them away).
        kept = set(role.permissions.exclude(pk__in=self.allowed_ids).values_list("pk", flat=True))
        child_ids = set(Permission.objects.filter(
            content_type__model__in=PERMISSION_CHILDREN).values_list("pk", flat=True))
        kept -= child_ids                      # record parts are recalculated from their parents below
        role.permissions.set(_with_children(kept | {p.pk for p in self.cleaned_data["permissions"]}))
        return role


# Role editor, grouped like NetSuite's role permissions (subtabs Transactions / Lists / Setup).
PERMISSION_GROUPS = [
    ("transactions", "Transactions", {"expensereport": "Expense reports"}),
    ("lists", "Lists", {
        "employee": "Employees", "expensecategory": "Expense categories",
        "expensetransactiontype": "Expense transaction types", "subsidiary": "Subsidiaries",
        "department": "Departments", "nsclass": "Classes", "location": "Locations", "currency": "Currencies",
        "currencyrate": "Exchange rates", "accountingperiod": "Accounting periods",
        "savedsearch": "Saved searches"}),
    ("setup", "Setup", {
        "approvalrule": "Approval rules", "approvalgroup": "Approval groups", "categorylimit": "Category limits",
        "customfield": "Custom fields", "documentnumbering": "Document numbering",
        "advancepolicy": "Cash advance policy", "allowancerate": "Mileage and per diem rates",
        "budget": "Budgets", "corporatecard": "Corporate cards", "cardtransaction": "Card transactions",
        "deletedrecord": "Deleted records",
        "approvaldelegation": "Out-of-office delegations",
        "membership": "Users", "tenantrole": "Roles", "netsuiteconnection": "NetSuite connection",
        "integrationlog": "Integration log", "synclog": "Sync log"}),
]
# Parts of a record: not shown, they follow their parent's permissions.
PERMISSION_CHILDREN = {"expenseline": "expensereport", "approvalrulestep": "approvalrule",
                       "customfieldoption": "customfield"}


def _permission_grid(permissions):
    """[{key, label, rows: [{label, ordered: [perm per action], extra: [perm]}]}] for the role editor."""
    known = {model: (gi, label) for gi, (_, _, models) in enumerate(PERMISSION_GROUPS)
             for model, label in models.items()}
    rows = {}
    for p in permissions:
        model = p.content_type.model
        if model in PERMISSION_CHILDREN:
            continue
        group_index, label = known.get(model, (2, None))     # anything new: Setup
        if label is None:
            cls = p.content_type.model_class()
            label = cls._meta.verbose_name_plural.capitalize() if cls else model
        row = rows.setdefault(model, {"label": label, "group": group_index, "cells": {}, "extra": []})
        action = p.codename.split("_", 1)[0]
        if action in ACTIONS and p.codename == f"{action}_{model}":
            row["cells"][action] = p
        else:
            row["extra"].append(p)
    groups = [{"key": key, "label": label, "rows": []} for key, label, _ in PERMISSION_GROUPS]
    for row in rows.values():
        row["ordered"] = [row["cells"].get(a) for a in ACTIONS]
        groups[row["group"]]["rows"].append(row)
    for group in groups:
        group["rows"].sort(key=lambda r: r["label"])
    return [g for g in groups if g["rows"]]


def _with_children(permission_ids):
    """Add the permissions of record parts (lines, steps, options) matching their parent's."""
    chosen = list(Permission.objects.filter(pk__in=permission_ids).select_related("content_type"))
    wanted = set()
    for p in chosen:
        for child, parent in PERMISSION_CHILDREN.items():
            if p.content_type.model == parent and p.codename == f"{p.codename.split('_', 1)[0]}_{parent}":
                wanted.add((p.content_type.app_label, f"{p.codename.split('_', 1)[0]}_{child}"))
    extra = [perm.pk for perm in Permission.objects.select_related("content_type")
             if (perm.content_type.app_label, perm.codename) in wanted] if wanted else []
    return set(permission_ids) | set(extra)


class MemberForm(SetupForm):
    """
    A person's access to this account: their login (by e-mail, shared with any other
    accounts they belong to) plus this account's roles.

    Name, e-mail and password belong to the login. They can be set here only while
    the login is used by this account alone; a person who works for several
    accounts manages them themselves, so one account cannot lock them out of another.
    """

    email = forms.EmailField(label="E-mail (login)")
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    password1 = forms.CharField(label="Password", required=False, widget=forms.PasswordInput(render_value=False),
                                help_text="For a new login. Leave empty to keep the current password; a new login "
                                          "without a password cannot sign in until one is set.")
    password2 = forms.CharField(label="Repeat password", required=False, widget=forms.PasswordInput)

    class Meta:
        model = Membership
        fields = ["email", "first_name", "last_name", "password1", "password2", "is_active", "is_admin", "roles"]
        labels = {"is_active": "Active (can open this account)", "roles": "Roles"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        editor = self.request.user if self.request else None
        login = self.instance.user if self.instance.pk else None
        self.login = login
        if login is not None:
            self.initial.update(email=login.email, first_name=login.first_name, last_name=login.last_name)
            self.shared = Membership.all_tenants.filter(user=login).exclude(pk=self.instance.pk).exists() \
                or login.is_superuser
            if self.shared:
                for name in ("email", "first_name", "last_name", "password1", "password2"):
                    self.fields[name].disabled = True
                self.fields["email"].help_text = ("This login is also used for other accounts, so its name, "
                                                  "e-mail and password are managed by the person.")
        else:
            self.shared = False
        roles = TenantRole.objects.prefetch_related("permissions__content_type").order_by("name")
        if editor and not is_account_admin(editor):
            own = editor.get_all_permissions()
            allowed = [r for r in roles
                       if all(f"{p.content_type.app_label}.{p.codename}" in own for p in r.permissions.all())]
            self.fields["roles"].queryset = TenantRole.objects.filter(pk__in=[r.pk for r in allowed])
            self.fields["is_admin"].disabled = True     # only administrators make administrators
        else:
            self.fields["roles"].queryset = TenantRole.objects.order_by("name")
        self.fields["roles"].required = False

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        other = User.objects.filter(email__iexact=email)
        if self.login is not None:
            other = other.exclude(pk=self.login.pk)
        if self.login is not None and other.exists():
            raise forms.ValidationError("Another login already uses this e-mail address.")
        if self.login is None and Membership.objects.filter(user__email__iexact=email).exists():
            raise forms.ValidationError("This person already has access to this account.")
        return email

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if (p1 or p2) and not self.shared:
            if p1 != p2:
                self.add_error("password2", "The passwords do not match.")
            else:
                from tenants.context import get_current_tenant
                from tenants.security import accounts_of, check_password

                accounts = {*accounts_of(self.login), get_current_tenant()} - {None}
                try:   # Django's rules plus the strictest password rules of the person's accounts
                    check_password(p1, self.login, tenants=accounts)
                except forms.ValidationError as exc:
                    self.add_error("password1", exc)
        editor = self.request.user if self.request else None
        if editor and self.login is not None and self.login.pk == editor.pk:
            if data.get("is_active") is False:
                self.add_error("is_active", "You cannot remove your own access.")
            if self.instance.is_admin and not data.get("is_admin"):
                self.add_error("is_admin", "You cannot remove your own administrator rights.")
        if editor and self.instance.pk and not is_account_admin(editor):
            self._hidden_roles = set(self.instance.roles.exclude(
                pk__in=self.fields["roles"].queryset).values_list("pk", flat=True))
        # the plan's user limit: adding someone, or making an inactive member active again
        becomes_active = data.get("is_active", True) and not (self.instance.pk and self.instance.is_active)
        if becomes_active:
            from tenants.context import get_current_tenant
            from tenants.usage import user_limit_problem

            tenant = get_current_tenant()
            problem = user_limit_problem(tenant) if tenant else ""
            if problem:
                self.add_error(None, problem)
        return data

    def save(self, commit=True):
        data = self.cleaned_data
        login = self.login
        if login is None:   # existing login (another account) or a new one
            login = User.objects.filter(email__iexact=data["email"]).first()
            self.joined_existing = login is not None
            if login is None:
                login = User(username=data["email"], email=data["email"],
                             first_name=data.get("first_name", ""), last_name=data.get("last_name", ""))
                if data.get("password1"):
                    login.set_password(data["password1"])
                else:
                    login.set_unusable_password()
                login.save()
        elif not self.shared:
            login.email = login.username = data["email"]
            login.first_name, login.last_name = data.get("first_name", ""), data.get("last_name", "")
            if data.get("password1"):
                login.set_password(data["password1"])
            login.save()
        membership = self.instance
        if membership.pk is None:   # already a member (e.g. added meanwhile): update that membership
            membership = Membership.objects.filter(user=login).first() or membership
        membership.user = login
        membership.is_active = data.get("is_active", True)
        if not self.fields["is_admin"].disabled:
            membership.is_admin = data.get("is_admin", False)
        membership.save()
        membership.roles.set({r.pk for r in data["roles"]} | getattr(self, "_hidden_roles", set()))
        return membership


def netsuite_field_catalog():
    """
    The account's NetSuite custom fields on Expense Report ({"header": [...], "line": [...]}),
    cached for 10 minutes. Returns (catalog, error text).
    """
    from django.core.cache import cache

    from netsuite.client import get_client
    from tenants.context import require_tenant

    key = f"ns-fields:{require_tenant().pk}:{require_tenant().netsuite.updated_at.timestamp()}"
    catalog = cache.get(key)
    if catalog is None:
        try:
            catalog = get_client().record_fields("expensereport")
        except Exception as exc:   # sign-in or permission problems: fall back to typing the ID
            return {"header": [], "line": []}, str(exc)
        cache.set(key, catalog, 600)
    return catalog, ""


# Portal type -> NetSuite field types it can be sent to
COMPATIBLE = {"text": {"text"}, "number": {"number", "text"}, "date": {"date", "text"},
              "checkbox": {"checkbox"}, "list": {"list"}, "ns_list": {"list"}}


class CustomFieldForm(SetupForm):
    class Meta:
        model = CustomField
        fields = ["scope", "label", "key", "field_type", "ns_field", "ns_list", "required", "default",
                  "help_text", "order", "transaction_types", "is_active"]
        labels = {"field_type": "Type", "scope": "Where"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["key"].required = False
        self.fields["key"].help_text = "Internal name (letters, digits, _). Filled in from the label if empty."
        self.fields["transaction_types"].queryset = _active(ExpenseTransactionType)
        self.catalog, self.catalog_error = netsuite_field_catalog()
        self.fields["ns_field"].widget.attrs.update(list="ns-field-options", autocomplete="off",
                                                    placeholder="custbody_… or custcol_…")
        self.used = bool(self.instance.pk) and self.instance.is_used()
        if self.instance.pk:
            self.fields["key"].disabled = True
        if self.used:   # existing values must keep meaning the same thing
            for name in ("scope", "field_type"):
                self.fields[name].disabled = True
                self.fields[name].help_text = "Cannot change: reports already have values for this field."

    def clean_key(self):
        from django.utils.text import slugify

        key = self.cleaned_data.get("key") or slugify(self.data.get(self.add_prefix("label"), "")).replace("-", "_")
        key = key.replace("-", "_")[:50]
        if not key:
            raise forms.ValidationError("Enter a key.")
        return key

    def clean(self):
        data = super().clean()
        scope, kind, ns_field = data.get("scope"), data.get("field_type"), data.get("ns_field", "")
        if data.get("key") and CustomField.objects.filter(scope=scope, key=data["key"]).exclude(
                pk=self.instance.pk).exists():
            self.add_error("key", "This account already has a field with this key here.")
        if ns_field:
            prefix = "custbody" if scope == CustomField.Scope.HEADER else "custcol"
            if not ns_field.startswith(prefix):
                self.add_error("ns_field", f"A {'header' if prefix == 'custbody' else 'line'} field goes to a "
                                           f"{prefix}_… field in NetSuite.")
            known = {f["id"]: f for f in self.catalog.get("header" if prefix == "custbody" else "line", [])}
            if ns_field in known and kind and known[ns_field]["type"] not in COMPATIBLE.get(kind, set()):
                self.add_error("ns_field", f"{ns_field} is a {known[ns_field]['type']} field in NetSuite; "
                                           f"it cannot take a {CustomField.Type(kind).label.lower()} value.")
        if kind == CustomField.Type.NETSUITE_LIST and not data.get("ns_list"):
            self.add_error("ns_list", "Enter the NetSuite custom list or record the options come from.")
        if kind != CustomField.Type.NETSUITE_LIST:
            data["ns_list"] = ""
        if data.get("default") and kind and kind not in CustomField.LIST_TYPES:
            from . import custom_fields as cf
            probe = CustomField(field_type=kind, label="Default value")
            try:
                cf.form_field(probe, required=False).clean(data["default"])
            except forms.ValidationError:
                self.add_error("default", "This default does not fit the type.")
        return data


class CustomFieldOptionForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = CustomFieldOption
        fields = ["value", "label", "order", "is_active"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._style()


OptionFormSet = forms.inlineformset_factory(
    CustomField, CustomFieldOption, form=CustomFieldOptionForm, extra=1, can_delete=True)


def private_key_problem(pem: str) -> str:
    """Why a PEM private key cannot be used to sign, or '' when it can."""
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    try:
        load_pem_private_key(pem.strip().encode(), password=None)
    except TypeError:
        return "This private key is protected with a password. Export it without one (openssl … -nodes)."
    except (ValueError, Exception):   # cryptography raises ValueError or UnsupportedAlgorithm
        return ("This private key cannot be read. Paste the whole private key file, from "
                "-----BEGIN PRIVATE KEY----- to -----END PRIVATE KEY-----.")
    return ""


class ConnectionForm(StyledFieldsMixin, forms.ModelForm):
    """Setup → NetSuite connection. Secrets are write-only: blank keeps the stored value."""

    SECRETS = ("private_key", "consumer_key", "consumer_secret", "token_id", "token_secret")
    private_key = forms.CharField(
        label="Private key (PEM)", required=False, strip=False,
        widget=forms.Textarea(attrs={"rows": 4, "spellcheck": "false"}),
        help_text="Paste the content of netsuite_private_key.pem. Stored encrypted; never shown again.")
    private_key_file = forms.FileField(label="…or upload the key file", required=False)

    class Meta:
        model = NetSuiteConnection
        fields = ["auth_mode", "account_id", "client_id", "certificate_id", "private_key", "jwt_algorithm",
                  "consumer_key", "consumer_secret", "token_id", "token_secret", "sync_on_approve",
                  "mark_supervisor_approved", "send_document_number", "external_id_prefix", "receipt_restlet_script_id",
                  "receipt_restlet_deploy_id", "timeout"]
        widgets = {k: forms.PasswordInput(render_value=False)
                   for k in ("consumer_key", "consumer_secret", "token_id", "token_secret")}

    def __init__(self, *a, **kw):
        kw.pop("request", None)
        super().__init__(*a, **kw)
        for name in self.SECRETS:
            self.fields[name].required = False
            self.initial[name] = ""
            if getattr(self.instance, name):
                self.fields[name].widget.attrs["placeholder"] = "•••••• stored – leave empty to keep"
        self._style()

    def clean(self):
        data = super().clean()
        upload = data.get("private_key_file")
        if upload:
            text = upload.read(64 * 1024).decode("utf-8", "replace")
            if "PRIVATE KEY" not in text:
                self.add_error("private_key_file", "This is not a PEM private key (the certificate goes to NetSuite).")
            data["private_key"] = text
        key = data.get("private_key", "")
        if key and "PRIVATE KEY" not in key:
            self.add_error("private_key", "Paste the private key (-----BEGIN PRIVATE KEY----- …), not the certificate.")
        elif key:
            problem = private_key_problem(key)
            if problem:
                self.add_error("private_key_file" if upload else "private_key", problem)
        for name in self.SECRETS:   # blank: keep what is stored
            if not data.get(name):
                data[name] = getattr(NetSuiteConnection.objects.get(pk=self.instance.pk), name) \
                    if self.instance.pk else ""
        mode = data.get("auth_mode")
        need = {"oauth2": ("account_id", "client_id", "certificate_id", "private_key"),
                "tba": ("account_id", "consumer_key", "consumer_secret", "token_id", "token_secret")}.get(mode, ())
        for name in need:
            if not data.get(name):
                self.add_error(name if name in self.fields else None, "Required for this sign-in mode.")
        return data


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
@dataclass
class Column:
    label: str
    value: Callable
    css: str = ""


def col(label, attr_or_fn, css=""):
    fn = attr_or_fn if callable(attr_or_fn) else (lambda o, a=attr_or_fn: _display(o, a))
    return Column(label, fn, css)


def _display(obj, attr):
    value = obj
    for part in attr.split("__"):
        getter = getattr(value, f"get_{part}_display", None)
        value = getter() if getter else getattr(value, part, None)
        if value is None:
            return ""
    if isinstance(value, bool):
        return "✓" if value else ""
    return value


def _names(manager, empty="All"):
    return ", ".join(o.name for o in manager.all()) or empty


@dataclass
class Section:
    key: str
    label: str            # plural, for the menu and the list title
    singular: str
    icon: str
    model: type
    columns: list
    form: type | None = None          # None: read-only (NetSuite data)
    can_add: bool = True
    can_delete: bool = True
    search: tuple = ("name",)
    queryset: Callable | None = None
    family: str = ""                  # sections shown as tabs on one page (e.g. NetSuite data)
    help: str = ""
    filters: list = field(default_factory=list)   # [(param, label, {value: Q})]
    tree: bool = False                # records with a parent: listed in hierarchy order, indented
    action: tuple = ()                # an extra page button: (label, url name, icon), e.g. Import
    feature: str = ""                 # tenants/features.py key: hidden and refused while it is turned off

    @property
    def read_only(self):
        return self.form is None

    def get_queryset(self):
        return self.queryset() if self.queryset else self.model._default_manager.all()

    def perm(self, action):
        return perm(self.model, action)

    def allowed(self, user, action=None):
        if self.feature and not enabled(self.feature):
            return False
        if action is None:
            return has_any_perm(user, self.model)
        if action == "view":   # view the record: any permission on the model
            return has_any_perm(user, self.model)
        if self.read_only and action != "view":
            return False
        if action == "add" and not self.can_add:
            return False
        if action == "delete" and not self.can_delete:
            return False
        return user.has_perm(self.perm(action))

    def list_url(self):
        return reverse("expenses:setup_list", args=[self.key])


def _reference(key, label, singular, model, icon="database", extra=(), form=None, **kw):
    return Section(key, label, singular, icon, model,
                   [col("Name", "name"), *extra, col("NetSuite ID", "ns_id", "text-slate-500"),
                    col("Active", "is_active"), col("Last synced", "last_synced", "text-slate-500")],
                   form=form, can_add=False, can_delete=False, family="netsuite", **kw)


def _segment(key, label, singular, model, extra):
    return _reference(key, label, singular, model,
                      extra=[*extra, col("Document number prefix", _prefix_column, "font-mono text-xs")],
                      form=prefix_form(model), search=("name", "doc_number_prefix"), tree=True,
                      queryset=lambda: model.objects.select_related(*{"parent", extra[-1].label.lower()}))



def _date_format_column(subsidiary):
    return subsidiary.get_date_format_display().split(" (")[0] if subsidiary.date_format else "–"


def _custom_conditions(obj):
    from .custom_fields import describe_conditions

    return describe_conditions(obj.custom_conditions) or "–"


def _card_status(t):
    if t.status == "on_report":
        return f"On {t.line.report.reference}"
    return "Excluded" if t.status == "excluded" else "Not on a report"


def _email_bounces():
    """Annotation: the member's e-mail address is suppressed (bounced or complained, tenants/mail.py)."""
    from django.db.models import Exists, OuterRef
    from django.db.models.functions import Lower

    from tenants.models import EmailSuppression

    return Exists(EmailSuppression.objects.filter(email=Lower(OuterRef("user__email"))))


SECTIONS = [
    Section("approval-rules", "Approval rules", "approval rule", "diagram-3", ApprovalRule,
            [col("Priority", "priority", "tabular-nums"), col("Name", "name"), col("Active", "is_active")],
            form=ApprovalRuleForm, search=("name", "description"),
            queryset=lambda: ApprovalRule.objects.prefetch_related("steps")),
    Section("approval-groups", "Approval groups", "approval group", "people", ApprovalGroup,
            [col("Name", "name"), col("Finance group", "is_finance"), col("Description", "description", "text-slate-500"),
             col("Members", lambda g: ", ".join(u.get_full_name() or u.username for u in g.members.all()) or "–")],
            form=ApprovalGroupForm, queryset=lambda: ApprovalGroup.objects.prefetch_related("members"),
            help="Any one member approves a group step. The Finance group also approves 'Finance' steps and "
                 "every report whose approver is not available."),
    Section("category-limits", "Category limits", "category limit", "sliders", CategoryLimit,
            [col("Category", "category"), col("Currency", "currency__symbol"),
             col("Max per line", lambda l: f"{l.max_amount:,.2f}", "text-right tabular-nums"),
             col("Action", lambda l: "Blocks submission" if l.blocking else "Warning"),
             col("Departments", lambda l: _names(l.departments)), col("Classes", lambda l: _names(l.classes)),
             col("Locations", lambda l: _names(l.locations)),
             col("Custom fields", lambda l: _custom_conditions(l))],
            form=CategoryLimitForm, search=("category__name", "currency__symbol"),
            queryset=lambda: CategoryLimit.objects.select_related("category", "currency").prefetch_related(
                "departments", "classes", "locations"),
            help="Empty department / class / location = all. When several limits match a line, the most "
                 "specific one applies; on a tie, the lowest.",
            filters=[("blocking", "Action", {"1": Q(blocking=True), "0": Q(blocking=False)},
                      {"1": "Blocks submission", "0": "Warning"})]),
    Section("budgets", "Budgets", "budget", "piggy-bank", Budget,
            [col("Name", "name"), col("Year", "year"), col("Period", lambda b: b.get_period_display()),
             col("Amount", lambda b: f"{b.amount:,.2f} {b.currency.symbol}", "text-right tabular-nums"),
             col("For", lambda b: " · ".join(str(getattr(b, f)) for f in ("subsidiary", "department", "ns_class",
                                                                           "location", "category")
                                             if getattr(b, f + "_id")) or "Everything"),
             col("Action", lambda b: "Blocks submission" if b.blocking else "Warning"), col("Active", "is_active")],
            form=BudgetForm, search=("name",),
            queryset=lambda: Budget.objects.select_related("currency", "subsidiary", "department", "ns_class",
                                                           "location", "category"),
            help="Spending of submitted reports per month, quarter or year against an amount. Reports that would "
                 "exceed a budget get a warning, or cannot be submitted. Budget against actual is on the "
                 "Dashboard.",
            filters=[("active", "Status", {"1": Q(is_active=True), "0": Q(is_active=False)},
                      {"1": "Active", "0": "Inactive"})]),
    Section("corporate-cards", "Corporate cards", "corporate card", "credit-card", CorporateCard,
            [col("Card", lambda c: str(c)), col("Employee", "employee"), col("Active", "is_active")],
            form=CorporateCardForm, search=("last4", "name", "employee__name"),
            queryset=lambda: CorporateCard.objects.select_related("employee"),
            help="Who holds which card. Imported card transactions go to the card holder by the last 4 digits."),
    Section("card-transactions", "Card transactions", "card transaction", "credit-card-2-front", CardTransaction,
            [col("Date", "transaction_date"), col("Merchant", "merchant"),
             col("Amount", lambda t: f"{t.amount:,.2f} {t.currency.symbol}", "text-right tabular-nums"),
             col("Card", lambda t: str(t.card) if t.card_id else "Unknown card"),
             col("Employee", lambda t: t.employee.name if t.employee_id else "–"),
             col("Status", _card_status)],
            form=CardTransactionForm, can_add=False, can_delete=False,   # bank records: exclude, don't delete
            search=("merchant", "reference", "employee__name"),
            queryset=lambda: CardTransaction.objects.select_related("currency", "card", "employee", "line__report"),
            action=("Import statement", "expenses:card_import", "upload"),
            help="Charges on corporate cards, imported from the card statement. Employees add them to their "
                 "reports (Expense → Card transactions); they are not reimbursed.",
            filters=[("status", "Status", {"open": Q(line=None, excluded=False), "report": Q(line__isnull=False),
                                           "excluded": Q(excluded=True), "unknown": Q(card=None)},
                      {"open": "Not on a report", "report": "On a report", "excluded": "Excluded",
                       "unknown": "Unknown card"})]),
    Section("expense-categories", "Expense categories", "expense category", "tags", ExpenseCategory,
            [col("Name", "name"), col("Description", "description", "text-slate-500"),
             col("Receipt required", "requires_receipt"), col("Limits", lambda c: c.limit_count or "", "tabular-nums"),
             col("Active", "is_active")],
            form=ExpenseCategoryForm, can_add=False, can_delete=False,
            queryset=lambda: ExpenseCategory.objects.annotate(limit_count=Count("limits")),
            help="Categories come from NetSuite. The portal adds the receipt rule; limits are under "
                 "Category limits."),
    Section("document-numbering", "Document numbering", "document numbering", "123", DocumentNumbering,
            [col("Document type", "document_type"), col("In use", "enabled"),
             col("Prefix", "prefix", "font-mono text-xs"),
             col("Suffix", "suffix", "font-mono text-xs"), col("Minimum digits", "min_digits", "tabular-nums"),
             col("Example", lambda d: numbering.example(d) if d.enabled else "ER-00012", "font-mono text-xs"),
             col("Restarts at 1", lambda d: numbering.restart_description(d.prefix, d.suffix) if d.enabled else "–")],
            form=DocumentNumberingForm, can_add=False, can_delete=False, search=(),
            queryset=lambda: DocumentNumbering.objects.order_by("document_type"),
            help="How expense reports are numbered: one row per document type, like NetSuite's Auto-Generated "
                 "Numbers. Parameters: " + numbering.VALID_LIST + ". The parameters used decide when numbering "
                 "restarts at 1, e.g. {yy}: every year. A type not in use keeps the ER-00012 reference."),
    Section("mileage-per-diem", "Mileage and per diem", "mileage / per diem rate", "speedometer2", AllowanceRate,
            [col("Name", "name"), col("Kind", "kind"),
             col("Rate", lambda r: f"{r.rate.normalize():,f} {r.currency.symbol} per {r.unit}", "tabular-nums"),
             col("Category", "category"), col("Used on lines", lambda r: r.line_count or "", "tabular-nums"),
             col("Active", "is_active")],
            form=AllowanceRateForm, search=("name",),
            queryset=lambda: AllowanceRate.objects.select_related("currency", "category").annotate(
                line_count=Count("lines")),
            help="Rates for mileage (per kilometre) and per diem (per day). On an expense line, choose the rate and "
                 "enter the kilometres or days: the amount is calculated and no receipt is needed. Rates in use "
                 "cannot be deleted: deactivate them instead.",
            filters=[("kind", "Kind", {"mileage": Q(kind="mileage"), "per_diem": Q(kind="per_diem")},
                      {"mileage": "Mileage", "per_diem": "Per diem"})]),
    Section("cash-advance-policy", "Cash advance policy", "cash advance policy", "cash-coin", AdvancePolicy,
            [col("Maximum open advances", lambda p: p.max_open or "No limit"),
             col("Maximum outstanding", lambda p: ", ".join(f"{k} {Decimal(v):,.2f}" for k, v in
                                                            sorted((p.max_outstanding or {}).items())) or "No limit"),
             col("Settle within", lambda p: f"{p.settle_within_days} days" if p.settle_within_days else "No deadline"),
             col("Action", lambda p: "Blocks submission" if p.blocking else "Warning"),
             col("Reminders", lambda p: f"after {p.reminder_days} days" if p.reminder_days else "Off")],
            form=AdvancePolicyForm, can_add=False, can_delete=False, search=(),
            help="Limits on Cash Advances each employee may have open (submitted, approved or paid and not yet "
                 "settled), a settlement deadline, and settlement reminders. Empty settings are switched off."),
    Section("delegations", "Out-of-office delegations", "delegation", "calendar-range", ApprovalDelegation,
            [col("Approver", lambda d: d.delegator.get_full_name() or d.delegator.username),
             col("Approves for them", lambda d: d.delegate.get_full_name() or d.delegate.username),
             col("From", "start_date"), col("To", "end_date"), col("Reason", "reason", "text-slate-500")],
            form=DelegationAdminForm, search=("delegator__username", "delegator__first_name",
                                               "delegate__username", "delegate__first_name", "reason"),
            queryset=lambda: ApprovalDelegation.objects.select_related("delegator", "delegate").order_by(
                "-start_date")),
    Section("custom-fields", "Custom fields", "custom field", "input-cursor-text", CustomField,
            [col("Label", "label"), col("Where", lambda f: "Header" if f.scope == "header" else "Line"),
             col("Type", "field_type"), col("NetSuite field", lambda f: f.ns_field or "–", "font-mono text-xs"),
             col("Applies to", lambda f: ", ".join(t.name for t in f.transaction_types.all()) or "All types"),
             col("Required", "required"), col("Active", "is_active")],
            form=CustomFieldForm, search=("label", "key", "ns_field"),
            queryset=lambda: CustomField.objects.prefetch_related("transaction_types"),
            help="Fields this account adds to its expense reports (header) or expense lines (a sublist "
                 "column), each sent to a NetSuite custom field. Fields with values cannot be deleted: "
                 "deactivate them instead."),
    Section("users", "Users", "user", "person-badge", Membership,
            [col("E-mail", lambda m: (m.user.email or m.user.username) + (" (bounces)" if m.email_bounces else "")),
             col("Name", lambda m: m.user.get_full_name()),
             col("Roles", lambda m: ", ".join(r.name for r in m.roles.all()) or "–"),
             col("Administrator", "is_admin"), col("Active", "is_active")],
            form=MemberForm, can_delete=False, search=("user__email", "user__first_name", "user__last_name"),
            queryset=lambda: Membership.objects.select_related("user").prefetch_related("roles").annotate(
                email_bounces=_email_bounces()).order_by("user__email"),
            help="People with access to this account. One login per e-mail address: someone who works for "
                 "several accounts uses the same login and switches between them. Remove access by "
                 "unticking Active, so their history stays.",
            filters=[("active", "Status", {"1": Q(is_active=True), "0": Q(is_active=False)},
                      {"1": "Active", "0": "Inactive"})]),
    Section("roles", "Roles", "role", "shield-lock", TenantRole,
            [col("Name", "name"), col("Description", "description", "text-slate-500"),
             col("Users", lambda r: r.user_count, "tabular-nums"),
             col("Permissions", lambda r: r.perm_count, "tabular-nums")],
            form=RoleForm,
            queryset=lambda: TenantRole.objects.annotate(
                user_count=Count("memberships", distinct=True),
                perm_count=Count("permissions", distinct=True)).order_by("name"),
            help="A role is a set of permissions. People work in one role at a time and can switch, like "
                 "NetSuite. You can only grant permissions you hold yourself."),
    Section("employees", "Employees", "employee", "person-vcard", Employee,
            [col("Name", "name"), col("Subsidiary", "subsidiary"), col("Department", "department"),
             col("Supervisor", "supervisor"), col("Portal login", "user"),
             col("Expense delegates", lambda e: ", ".join(u.get_full_name() or u.email for u in e.expense_delegates.all())
                 or "–"),
             col("Active", "is_active")],
            form=EmployeeForm, can_add=False, can_delete=False, search=("name", "email", "entity_id"),
            queryset=lambda: Employee.objects.select_related("subsidiary", "department", "supervisor", "user")
            .prefetch_related("expense_delegates"),
            help="Employees come from NetSuite. Here you set their portal login and their expense delegates: "
                 "people who can enter and submit expense reports for them."),
    # --- NetSuite reference data (read-only, shown as tabs on one page) ---------------
    _segment("subsidiaries", "Subsidiaries", "subsidiary", Subsidiary,
             [col("Parent", "parent"), col("Date format", _date_format_column, "font-mono text-xs"),
              col("Amount format", lambda s: s.number_format or "–", "font-mono text-xs"),
              col("Currency", "currency")]),
    _segment("departments", "Departments", "department", Department, [col("Parent", "parent")]),
    _segment("classes", "Classes", "class", NsClass, [col("Parent", "parent")]),
    _segment("locations", "Locations", "location", Location, [col("Parent", "parent")]),
    _reference("currencies", "Currencies", "currency", Currency, extra=[col("Symbol", "symbol")],
               search=("name", "symbol")),
    _reference("transaction-types", "Transaction types", "transaction type", ExpenseTransactionType,
               extra=[col("Kind", "kind")]),
    _reference("accounting-periods", "Accounting periods", "accounting period", AccountingPeriod,
               extra=[col("Start", "start_date"), col("End", "end_date"), col("Closed", "closed"),
                      col("A/P locked", "ap_locked"), col("All locked", "all_locked")],
               queryset=lambda: AccountingPeriod.objects.order_by("-start_date")),
    Section("exchange-rates", "Exchange rates", "exchange rate", "currency-exchange", CurrencyRate,
            [col("Date", "effective_date"), col("From", "currency__symbol"), col("To", "base_currency__symbol"),
             col("Rate", lambda r: f"{r.rate.normalize():f}", "text-right tabular-nums"),
             col("Last synced", "last_synced", "text-slate-500")],
            form=None, can_add=False, can_delete=False, family="netsuite",
            search=("currency__symbol", "base_currency__symbol"),
            queryset=lambda: CurrencyRate.objects.select_related("currency", "base_currency").order_by(
                "-effective_date", "currency__symbol")),
]
BY_KEY = {s.key: s for s in SECTIONS}
FAMILIES = {"netsuite": "NetSuite data"}

# Setup → Enable features: sections that belong to an optional feature
for _key, _feature in {
    "approval-rules": "approvals", "approval-groups": "approvals", "delegations": "approvals",
    "budgets": "budgets", "corporate-cards": "corporate_cards", "card-transactions": "corporate_cards",
    "mileage-per-diem": "mileage_per_diem", "cash-advance-policy": "cash_advance",
    "departments": "departments", "classes": "classes", "locations": "locations",
}.items():
    BY_KEY[_key].feature = _feature

# The Setup menu, grouped like NetSuite's Setup (Company, Users/Roles, Accounting lists …).
# Each entry: a section key, or a named page (see menu()).
SETUP_GROUPS = [
    ("company", "Company", "building-gear", ["getting-started", "account-settings", "enable-features",
                                              "formats"]),
    ("users", "Users and roles", "people", ["users", "roles", "employees", "deleted-records"]),
    ("approvals", "Approvals", "diagram-3", ["approval-rules", "approval-groups", "delegations"]),
    ("policies", "Expense policies", "shield-check", ["expense-categories", "category-limits", "budgets",
                                                       "mileage-per-diem", "cash-advance-policy"]),
    ("cards", "Corporate cards", "credit-card", ["corporate-cards", "card-transactions"]),
    ("customization", "Customization", "ui-checks", ["custom-fields", "document-numbering"]),
    ("integration", "NetSuite integration", "arrow-left-right", ["netsuite-connection", "netsuite-data",
                                                                  "integration"]),
]


def family_tabs(section, user):
    return [s for s in SECTIONS if section.family and s.family == section.family and s.allowed(user)]


# ---------------------------------------------------------------------------
# Sidebar menu
# ---------------------------------------------------------------------------
def menu(request, approval_count=0, has_team=False, onboarding=None):
    """[{label, items: [{label, url, icon, active, badge, children}]}] for the sidebar.
    Dashboard first; then Expense, Searches and Setup (in sub-groups, see SETUP_GROUPS)."""
    user = request.user
    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else ""
    current_key = match.kwargs.get("key") if match else None
    current = BY_KEY.get(current_key)

    def item(label, url, icon, active=False, badge=None):
        return {"label": label, "url": url, "icon": icon, "active": active, "badge": badge}

    groups = [{"label": "", "items": [item(_("Dashboard"), reverse("expenses:dashboard"), "speedometer",
                                           url_name == "dashboard")]}]
    expense = [
        item(_("My reports"), reverse("expenses:report_list"), "receipt",
             url_name in ("report_list", "report_create", "report_detail", "report_edit", "settlement_edit")),
    ]
    if enabled("approvals") or approval_count:      # pending reports can still be decided after turning it off
        expense.append(item(_("Approvals"), reverse("expenses:approval_list"), "check2-square",
                            url_name == "approval_list", approval_count or None))
    if has_team:
        expense.append(item(_("Team reports"), reverse("expenses:team_list"), "people", url_name == "team_list"))
    if enabled("corporate_cards"):
        from . import cards

        from .models import CorporateCard
        from .services import enterable_employees

        card_count = cards.open_for(user).count()
        if card_count or url_name == "card_transactions" or CorporateCard.objects.filter(
                employee__in=enterable_employees(user)).exists():
            expense.append(item(_("Card transactions"), reverse("expenses:card_transactions"), "credit-card",
                                url_name == "card_transactions", card_count or None))
    if enabled("recurring_reports"):
        expense.append(item(_("Recurring reports"), reverse("expenses:recurring_list"), "arrow-repeat",
                            url_name in ("recurring_list", "recurring_edit")))
    if enabled("approvals"):
        expense.append(item(_("Out of office"), reverse("expenses:delegations"), "calendar-x",
                            url_name == "delegations"))
    groups.append({"label": _("Expense"), "items": expense})

    if enabled("saved_searches"):
        from .models import SavedSearch
        from .searches import available

        pinned = list(available(user).filter(show_in_menu=True).order_by("name").values_list("pk", "name"))
        if pinned or user.has_perm("expenses.add_savedsearch") or SavedSearch.objects.exists():
            current_search = match.kwargs.get("pk") if match and url_name.startswith("search_") else None
            found = [item(_("Saved searches"), reverse("expenses:search_list"), "search",
                          url_name in ("search_list", "search_add") or (
                              url_name.startswith("search_") and current_search not in {p for p, _ in pinned}))]
            found += [item(name, reverse("expenses:search_run", args=[pk]), "table", current_search == pk)
                      for pk, name in pinned]
            groups.append({"label": _("Searches"), "items": found})

    pages = _setup_pages(request, url_name, current, onboarding, item)
    setup = []
    for _key, label, icon, keys in SETUP_GROUPS:
        children = [pages[k] for k in keys if k in pages]
        if children:
            setup.append({**item(label, "", icon, any(c["active"] for c in children)), "children": children})
    if setup:
        setup.insert(0, item(_("Setup manager"), reverse("expenses:setup_manager"), "grid",
                             url_name == "setup_manager"))
        groups.append({"label": _("Setup"), "items": setup})
    return groups


def _setup_pages(request, url_name, current, onboarding, item) -> dict:
    """{key: menu item} of the Setup pages this user may open."""
    user = request.user
    in_account = getattr(request, "tenant", None) is not None
    pages = {}
    for s in SECTIONS:
        if s.family or not s.allowed(user):
            continue
        active = current is s or (s.key == "approval-rules" and url_name == "approval_rules")
        url = reverse("expenses:approval_rules") if s.key == "approval-rules" else s.list_url()
        pages[s.key] = item(s.label, url, s.icon, active)
    if onboarding is not None:
        done, total = onboarding
        pages["getting-started"] = item(_("Getting started"), reverse("expenses:getting_started"), "rocket-takeoff",
                                        url_name == "getting_started", f"{done}/{total}" if done < total else None)
    if is_account_admin(user) and in_account:
        pages["account-settings"] = item(_("Account settings"), reverse("tenants:account_settings"), "gear",
                                         url_name in ("account_settings", "sso_settings"))
        pages["enable-features"] = item("Enable features", reverse("tenants:enable_features"), "toggles",
                                        url_name == "enable_features")
    subsidiaries = BY_KEY["subsidiaries"]
    if subsidiaries.allowed(user, "change"):
        pages["formats"] = item("Regional formats", subsidiaries.list_url(), "calendar3",
                                current is subsidiaries)
    netsuite_tabs = [s for s in SECTIONS if s.family == "netsuite" and s.allowed(user)]
    if netsuite_tabs:
        pages["netsuite-data"] = item(FAMILIES["netsuite"], netsuite_tabs[0].list_url(), "database",
                                      bool(current and current.family == "netsuite" and current is not subsidiaries))
    from .deleted_views import can_view as can_view_deleted

    if in_account and can_view_deleted(user):
        pages["deleted-records"] = item("Deleted records", reverse("expenses:deleted_records"), "trash3",
                                        url_name in ("deleted_records", "deleted_record"))
    if has_any_perm(user, NetSuiteConnection):
        pages["netsuite-connection"] = item(_("NetSuite connection"), reverse("expenses:netsuite_connection"), "plug",
                                            url_name == "netsuite_connection")
    if user.has_perm("expenses.sync_expensereport"):
        pages["integration"] = item(_("NetSuite integration"), reverse("expenses:integration"), "arrow-left-right",
                                    url_name == "integration")
    elif user.has_perm("expenses.view_integrationlog"):
        pages["integration"] = item(_("Integration log"), reverse("expenses:integration"), "journal-text",
                                    url_name == "integration")
    return pages


def setup_overview(request, onboarding=None):
    """Setup manager: every Setup page this user may open, in the menu's groups."""
    pages = _setup_pages(request, "", None, onboarding,
                         lambda label, url, icon, active=False, badge=None: {"label": label, "url": url, "icon": icon,
                                                                            "badge": badge})
    return [{"key": key, "label": label, "icon": icon, "pages": [pages[k] for k in keys if k in pages]}
            for key, label, icon, keys in SETUP_GROUPS if any(k in pages for k in keys)]


__all__ = ["SECTIONS", "BY_KEY", "menu", "family_tabs", "has_any_perm", "IntegrationLog"]
