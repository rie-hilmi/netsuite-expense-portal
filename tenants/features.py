"""
Enable Features (Setup → Enable features), like NetSuite's page of the same name.

Each account turns optional features on or off. The choices are stored in
Tenant.features as {key: bool}; a key that is not stored uses its default (on),
so a new feature never changes what an existing account sees.

    from tenants.features import enabled
    if enabled("budgets"): ...

`enabled()` reads the active account (tenant_context); outside an account every
feature is on. Code that hides a feature must also refuse it (forms, services,
API), not only leave it out of the menu.
"""
from dataclasses import dataclass

from .context import get_current_tenant


@dataclass(frozen=True)
class Feature:
    key: str
    label: str
    help: str
    default: bool = True
    requires: str = ""   # another feature that must be on for this one to matter


GROUPS = [
    ("classifications", "Classifications", (
        "NetSuite segments on employees, reports and expense lines. Turned off, the segment is not shown, "
        "not sent to NetSuite and not used by approval rules, limits, budgets or role restrictions."), [
        Feature("departments", "Departments", "Department on employees and reports."),
        Feature("classes", "Classes", "Class on employees and reports."),
        Feature("locations", "Locations", "Location on employees and reports."),
    ]),
    ("transactions", "Transactions", (
        "The kinds of expense transaction people can create. Reimbursement is always available."), [
        Feature("petty_cash", "Petty cash", "Expenses paid from a petty cash fund."),
        Feature("cash_advance", "Cash advances", (
            "Money paid to an employee before spending, settled later with an expense report.")),
    ]),
    ("expenses", "Expenses", "Ways of entering expenses.", [
        Feature("corporate_cards", "Corporate cards", (
            "Company card transactions imported from the bank, matched to expense lines.")),
        Feature("mileage_per_diem", "Mileage and per diem", (
            "Expense lines calculated from a distance or a number of days.")),
        Feature("recurring_reports", "Recurring reports", (
            "Reports created automatically every month (e.g. phone or internet allowance).")),
        Feature("expense_delegates", "Expense delegates", (
            "People can enter reports for someone who made them their delegate.")),
    ]),
    ("approvals", "Approvals and controls", "How reports are checked before they are posted.", [
        Feature("approvals", "Approval routing", (
            "Reports go through approval rules before posting. Turned off, a submitted report is approved "
            "at once and sent to NetSuite.")),
        Feature("email_approval", "Approve from e-mail", (
            "Approvers can approve or reject with a link in the e-mail."), requires="approvals"),
        Feature("budgets", "Budgets", "Spending limits per period, checked when a report is submitted."),
    ]),
    ("collaboration", "Collaboration and analytics", "Working together on reports, and reporting.", [
        Feature("comments", "Comments", (
            "The Communication section on reports, with mentions and replies.")),
        Feature("saved_searches", "Saved searches", "Custom searches and their results."),
    ]),
]

FEATURES = {f.key: f for _key, _label, _help, items in GROUPS for f in items}


def stored(tenant) -> dict:
    return getattr(tenant, "features", None) or {}


def enabled(key: str, tenant=None) -> bool:
    """Whether the feature is on for `tenant` (default: the active account)."""
    feature = FEATURES[key]
    tenant = tenant if tenant is not None else get_current_tenant()
    if tenant is None:
        return True
    on = bool(stored(tenant).get(key, feature.default))
    if on and feature.requires:
        return enabled(feature.requires, tenant)
    return on


def all_flags(tenant=None) -> dict:
    """{key: bool} for every feature: for templates (`features.budgets`)."""
    return {key: enabled(key, tenant) for key in FEATURES}


def disabled_kinds(tenant=None) -> set:
    """Transaction kinds that are turned off."""
    return {kind for kind in ("petty_cash", "cash_advance") if not enabled(kind, tenant)}


SEGMENTS = {"department": "departments", "ns_class": "classes", "location": "locations"}


def segment_on(field: str, tenant=None) -> bool:
    """`field` is department, ns_class (or class) or location; any other field is always on."""
    key = SEGMENTS.get(field) or SEGMENTS.get("ns_" + field)
    return enabled(key, tenant) if key else True


def segments_off(tenant=None) -> set:
    """The segment fields (department, ns_class, location) that are turned off."""
    return {field for field, key in SEGMENTS.items() if not enabled(key, tenant)}


class FeatureOff(Exception):
    """Raised by services when the account has turned the feature off."""


def require_feature(key):
    """View decorator: 404 while the feature is turned off (the page does not exist for the account)."""
    from functools import wraps

    from django.http import Http404

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not enabled(key):
                raise Http404(f"{FEATURES[key].label} is turned off for this account.")
            return view(request, *args, **kwargs)
        return wrapper
    return decorator
