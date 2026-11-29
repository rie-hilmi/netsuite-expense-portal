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
from typing import Callable

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.password_validation import validate_password
from django.db.models import Count, Q
from django.urls import reverse

from .forms import StyledFieldsMixin
from .models import (
    AccountingPeriod, ApprovalDelegation, ApprovalGroup, ApprovalRule, ApprovalRuleStep, ApproverType,
    CategoryLimit, Currency, CurrencyRate, Department, Employee, ExpenseCategory, ExpenseTransactionType,
    IntegrationLog, Location, NsClass, Subsidiary,
)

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


def _active(model):
    return model.objects.filter(is_active=True).order_by("name")


def _user_label(u):
    name = u.get_full_name() or u.username
    return f"{name} ({u.email})" if u.email else name


class CategoryLimitForm(SetupForm):
    class Meta:
        model = CategoryLimit
        fields = ["category", "currency", "max_amount", "blocking", "departments", "classes", "locations"]
        labels = {"max_amount": "Maximum per line"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["currency"].queryset = _active(Currency)
        for name, model in (("departments", Department), ("classes", NsClass), ("locations", Location)):
            self.fields[name].queryset = _active(model)


class ApprovalGroupForm(SetupForm):
    class Meta:
        model = ApprovalGroup
        fields = ["name", "description", "is_finance", "members"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        members = self.fields["members"]
        members.queryset = User.objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        members.label_from_instance = _user_label


class ExpenseCategoryForm(SetupForm):
    class Meta:
        model = ExpenseCategory
        fields = ["requires_receipt"]
        help_texts = {"requires_receipt": "Lines in this category cannot be submitted without a receipt."}


class EmployeeForm(SetupForm):
    class Meta:
        model = Employee
        fields = ["user"]
        labels = {"user": "Portal login"}
        help_texts = {"user": "Linked automatically by e-mail address when empty. Change it here if needed."}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["user"].queryset = User.objects.order_by("username")
        self.fields["user"].label_from_instance = _user_label


class DelegationAdminForm(SetupForm):
    class Meta:
        model = ApprovalDelegation
        fields = ["delegator", "delegate", "start_date", "end_date", "reason"]
        widgets = {"start_date": forms.DateInput(attrs={"type": "date"}),
                   "end_date": forms.DateInput(attrs={"type": "date"})}
        labels = {"delegator": "Approver who is away", "delegate": "Approves for them"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        users = User.objects.filter(is_active=True).order_by("first_name", "last_name", "username")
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


class ApprovalRuleForm(SetupForm):
    class Meta:
        model = ApprovalRule
        fields = ["name", "priority", "is_active", "description", "subsidiary", "department", "ns_class",
                  "location", "transaction_type", "settlement", "min_amount", "max_amount"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}
        labels = {"min_amount": "Report total at least", "max_amount": "Report total at most"}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for name, model in (("subsidiary", Subsidiary), ("department", Department), ("ns_class", NsClass),
                            ("location", Location), ("transaction_type", ExpenseTransactionType)):
            self.fields[name].queryset = _active(model)
            self.fields[name].empty_label = "Any"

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
        self.fields["user"].queryset = User.objects.filter(is_active=True).order_by("first_name", "username")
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


# --- users and roles --------------------------------------------------------
MANAGED_PERMISSION_APPS = ("expenses", "auth")
HIDDEN_MODELS = {"historical", "idempotencykey", "reportapprovalstep", "syncloghistorical", "permission"}


def managed_permissions():
    qs = Permission.objects.filter(content_type__app_label__in=MANAGED_PERMISSION_APPS).select_related("content_type")
    return [p for p in qs.order_by("content_type__app_label", "content_type__model", "codename")
            if not any(p.content_type.model.startswith(h) for h in HIDDEN_MODELS)]


def grantable(user, permissions):
    """Permissions the user may hand out: their own (a superuser: all). Stops privilege escalation."""
    if user.is_superuser:
        return list(permissions)
    own = user.get_all_permissions()
    return [p for p in permissions if f"{p.content_type.app_label}.{p.codename}" in own]


class RoleForm(SetupForm):
    """A role is a Django group: a name plus a set of permissions."""

    class Meta:
        model = Group
        fields = ["name", "permissions"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        allowed = grantable(self.request.user, managed_permissions()) if self.request else managed_permissions()
        self.allowed_ids = {p.pk for p in allowed}
        self.fields["permissions"].queryset = Permission.objects.filter(pk__in=self.allowed_ids)
        self.fields["permissions"].required = False
        self.permission_grid = _permission_grid(allowed)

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
        role.permissions.set(kept | {p.pk for p in self.cleaned_data["permissions"]})
        return role


def _permission_grid(permissions):
    """Rows per model: {label, cells: {action: perm}, extra: [perm]} for the role editor."""
    rows = {}
    for p in permissions:
        ct = p.content_type
        row = rows.setdefault(ct.pk, {"label": ct.model_class()._meta.verbose_name_plural.capitalize()
                                      if ct.model_class() else ct.model, "cells": {}, "extra": []})
        action = p.codename.split("_", 1)[0]
        if action in ACTIONS and p.codename == f"{action}_{ct.model}":
            row["cells"][action] = p
        else:
            row["extra"].append(p)
    for row in rows.values():
        row["ordered"] = [row["cells"].get(a) for a in ACTIONS]
    return sorted(rows.values(), key=lambda r: r["label"])


class UserForm(SetupForm):
    password1 = forms.CharField(label="Password", required=False, widget=forms.PasswordInput(render_value=False),
                                help_text="Leave empty to keep the current password. A new user without a "
                                          "password cannot log in until one is set.")
    password2 = forms.CharField(label="Repeat password", required=False, widget=forms.PasswordInput)

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "is_active", "groups", "is_staff", "is_superuser"]
        labels = {"groups": "Roles", "is_active": "Active (can log in)",
                  "is_staff": "Django admin access", "is_superuser": "Administrator (all permissions)"}
        help_texts = {"is_staff": "Only needed for the fallback Django admin at /admin/.", "username": ""}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        editor = self.request.user if self.request else None
        roles = Group.objects.order_by("name").prefetch_related("permissions__content_type")
        if editor and not editor.is_superuser:
            own = editor.get_all_permissions()
            roles = [g for g in roles
                     if all(f"{p.content_type.app_label}.{p.codename}" in own for p in g.permissions.all())]
            self.fields["groups"].queryset = Group.objects.filter(pk__in=[g.pk for g in roles])
            del self.fields["is_superuser"]   # only administrators make administrators
        else:
            self.fields["groups"].queryset = Group.objects.order_by("name")
        self.fields["groups"].required = False

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 or p2:
            if p1 != p2:
                self.add_error("password2", "The passwords do not match.")
            else:
                try:
                    validate_password(p1, self.instance)
                except forms.ValidationError as exc:
                    self.add_error("password1", exc)
        editor = self.request.user if self.request else None
        if editor and self.instance.pk == editor.pk:
            if data.get("is_active") is False:
                self.add_error("is_active", "You cannot deactivate your own account.")
            if editor.is_superuser and "is_superuser" in self.fields and not data.get("is_superuser"):
                self.add_error("is_superuser", "You cannot remove your own administrator rights.")
        if editor and not editor.is_superuser:
            # Roles the editor cannot grant stay as they are.
            hidden = set(self.instance.groups.exclude(pk__in=self.fields["groups"].queryset).values_list(
                "pk", flat=True)) if self.instance.pk else set()
            self._hidden_groups = hidden
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("password1"):
            user.set_password(self.cleaned_data["password1"])
        elif not user.pk:
            user.set_unusable_password()
        user.save()
        groups = {g.pk for g in self.cleaned_data["groups"]} | getattr(self, "_hidden_groups", set())
        user.groups.set(groups)
        return user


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

    @property
    def read_only(self):
        return self.form is None

    def get_queryset(self):
        return self.queryset() if self.queryset else self.model._default_manager.all()

    def perm(self, action):
        return perm(self.model, action)

    def allowed(self, user, action=None):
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


def _reference(key, label, singular, model, icon="database", extra=(), **kw):
    return Section(key, label, singular, icon, model,
                   [col("Name", "name"), *extra, col("NetSuite ID", "ns_id", "text-slate-500"),
                    col("Active", "is_active"), col("Last synced", "last_synced", "text-slate-500")],
                   form=None, can_add=False, can_delete=False, family="netsuite", **kw)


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
             col("Locations", lambda l: _names(l.locations))],
            form=CategoryLimitForm, search=("category__name", "currency__symbol"),
            queryset=lambda: CategoryLimit.objects.select_related("category", "currency").prefetch_related(
                "departments", "classes", "locations"),
            help="Empty department / class / location = all. When several limits match a line, the most "
                 "specific one applies; on a tie, the lowest.",
            filters=[("blocking", "Action", {"1": Q(blocking=True), "0": Q(blocking=False)},
                      {"1": "Blocks submission", "0": "Warning"})]),
    Section("expense-categories", "Expense categories", "expense category", "tags", ExpenseCategory,
            [col("Name", "name"), col("Description", "description", "text-slate-500"),
             col("Receipt required", "requires_receipt"), col("Limits", lambda c: c.limit_count or "", "tabular-nums"),
             col("Active", "is_active")],
            form=ExpenseCategoryForm, can_add=False, can_delete=False,
            queryset=lambda: ExpenseCategory.objects.annotate(limit_count=Count("limits")),
            help="Categories come from NetSuite. The portal adds the receipt rule; limits are under "
                 "Category limits."),
    Section("delegations", "Out-of-office delegations", "delegation", "calendar-range", ApprovalDelegation,
            [col("Approver", lambda d: d.delegator.get_full_name() or d.delegator.username),
             col("Approves for them", lambda d: d.delegate.get_full_name() or d.delegate.username),
             col("From", "start_date"), col("To", "end_date"), col("Reason", "reason", "text-slate-500")],
            form=DelegationAdminForm, search=("delegator__username", "delegator__first_name",
                                               "delegate__username", "delegate__first_name", "reason"),
            queryset=lambda: ApprovalDelegation.objects.select_related("delegator", "delegate").order_by(
                "-start_date")),
    Section("users", "Users", "user", "person-badge", User,
            [col("Username", "username"), col("Name", lambda u: u.get_full_name()), col("E-mail", "email"),
             col("Roles", lambda u: ", ".join(g.name for g in u.groups.all()) or "–"),
             col("Administrator", "is_superuser"), col("Active", "is_active")],
            form=UserForm, can_delete=False, search=("username", "first_name", "last_name", "email"),
            queryset=lambda: User.objects.prefetch_related("groups").order_by("username"),
            help="Deactivate users rather than deleting them, so their history stays.",
            filters=[("active", "Status", {"1": Q(is_active=True), "0": Q(is_active=False)},
                      {"1": "Active", "0": "Inactive"})]),
    Section("roles", "Roles", "role", "shield-lock", Group,
            [col("Name", "name"), col("Users", lambda g: g.user_count, "tabular-nums"),
             col("Permissions", lambda g: g.perm_count, "tabular-nums")],
            form=RoleForm,
            queryset=lambda: Group.objects.annotate(user_count=Count("user", distinct=True),
                                                    perm_count=Count("permissions", distinct=True)).order_by("name"),
            help="A role is a set of permissions. Give users roles on the Users page. You can only grant "
                 "permissions you hold yourself."),
    Section("employees", "Employees", "employee", "person-vcard", Employee,
            [col("Name", "name"), col("Subsidiary", "subsidiary"), col("Department", "department"),
             col("Supervisor", "supervisor"), col("Portal login", "user"), col("Active", "is_active")],
            form=EmployeeForm, can_add=False, can_delete=False, search=("name", "email", "entity_id"),
            queryset=lambda: Employee.objects.select_related("subsidiary", "department", "supervisor", "user"),
            help="Employees come from NetSuite. Only the portal login can be changed here."),
    # --- NetSuite reference data (read-only, shown as tabs on one page) ---------------
    _reference("subsidiaries", "Subsidiaries", "subsidiary", Subsidiary, extra=[col("Currency", "currency")],
               queryset=lambda: Subsidiary.objects.select_related("currency")),
    _reference("departments", "Departments", "department", Department),
    _reference("classes", "Classes", "class", NsClass),
    _reference("locations", "Locations", "location", Location),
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


def family_tabs(section, user):
    return [s for s in SECTIONS if section.family and s.family == section.family and s.allowed(user)]


# ---------------------------------------------------------------------------
# Sidebar menu
# ---------------------------------------------------------------------------
def menu(request, approval_count=0, has_team=False):
    """[{label, items: [{label, url, icon, active, badge}]}] for the sidebar."""
    user = request.user
    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else ""
    current_key = match.kwargs.get("key") if match else None
    current = BY_KEY.get(current_key)

    def item(label, url, icon, active=False, badge=None):
        return {"label": label, "url": url, "icon": icon, "active": active, "badge": badge}

    expense = [
        item("My reports", reverse("expenses:report_list"), "receipt",
             url_name in ("report_list", "report_create", "report_detail", "report_edit")),
        item("Approvals", reverse("expenses:approval_list"), "check2-square", url_name == "approval_list",
             approval_count or None),
    ]
    if has_team:
        expense.append(item("Team reports", reverse("expenses:team_list"), "people", url_name == "team_list"))
    expense.append(item("Out of office", reverse("expenses:delegations"), "calendar-x", url_name == "delegations"))

    setup = []
    for s in SECTIONS:
        if s.family or not s.allowed(user):
            continue
        active = current is s or (s.key == "approval-rules" and url_name == "approval_rules")
        url = reverse("expenses:approval_rules") if s.key == "approval-rules" else s.list_url()
        setup.append(item(s.label, url, s.icon, active))
    netsuite_tabs = [s for s in SECTIONS if s.family == "netsuite" and s.allowed(user)]
    if netsuite_tabs:
        setup.append(item(FAMILIES["netsuite"], netsuite_tabs[0].list_url(), "database",
                          bool(current and current.family == "netsuite")))
    if user.has_perm("expenses.sync_expensereport"):
        setup.append(item("NetSuite integration", reverse("expenses:integration"), "arrow-left-right",
                          url_name == "integration"))
    if user.has_perm("expenses.view_integrationlog") and not user.has_perm("expenses.sync_expensereport"):
        setup.append(item("Integration log", reverse("expenses:integration"), "journal-text",
                          url_name == "integration"))

    groups = [{"label": "Expense", "items": expense}]
    if setup:
        groups.append({"label": "Setup", "items": setup})
    return groups


__all__ = ["SECTIONS", "BY_KEY", "menu", "family_tabs", "has_any_perm", "IntegrationLog"]
