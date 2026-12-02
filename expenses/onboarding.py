"""
Getting started (Setup → Getting started): the steps a new account's administrator goes through,
each detected from the data (nothing to tick by hand), and inviting employees by e-mail.
"""
import logging
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

logger = logging.getLogger("expenses")
CACHE_KEY = "onboarding_progress"
CACHE_SECONDS = 300


@dataclass
class Step:
    key: str
    title: str
    text: str
    done: bool
    url: str
    action: str
    required: bool = True
    status: str = ""


def steps(tenant) -> list[Step]:
    from tenants.models import Membership

    from .models import (
        AdvancePolicy, AllowanceRate, ApprovalGroup, ApprovalRule, CategoryLimit, DocumentNumbering, Employee,
        Subsidiary,
    )

    conn = tenant.netsuite
    employees = Employee.objects.filter(is_active=True)
    total = employees.exclude(email="").count()
    with_login = employees.exclude(email="").exclude(user=None).count()
    finance = ApprovalGroup.finance()
    finance_members = finance.members.filter(is_active=True).count() if finance else 0
    policy = AdvancePolicy.objects.first()
    members = Membership.objects.filter(is_active=True).count()
    out = [
        Step("account", "Name, logo and time zone",
             "How the account appears to its users, and the time zone used for dates and reminders.",
             bool(tenant.logo or tenant.time_zone), reverse("tenants:account_settings"), "Account settings"),
        Step("netsuite", "Connect NetSuite",
             "Sign in to your NetSuite account (OAuth 2.0 machine-to-machine is recommended) and test the connection. "
             "Until then the account uses simulated demo data.",
             conn.auth_mode != conn.AuthMode.MOCK, reverse("expenses:netsuite_connection"), "NetSuite connection",
             status="Demo mode (simulated NetSuite)" if conn.auth_mode == conn.AuthMode.MOCK
             else conn.get_auth_mode_display()),
        Step("data", "Pull the data from NetSuite",
             "Employees, subsidiaries, departments, classes, locations, categories, currencies and exchange rates. "
             "It refreshes every night by itself.",
             employees.exists() and Subsidiary.objects.exists(), reverse("expenses:integration"),
             "NetSuite integration",
             status=f"{employees.count()} employees, {Subsidiary.objects.count()} subsidiaries"),
        Step("finance", "Finance approval group",
             "Finance approves 'Finance' steps and every report whose approver is not available. Add at least one person.",
             finance_members > 0,
             reverse("expenses:setup_edit", args=["approval-groups", finance.pk]) if finance
             else reverse("expenses:setup_list", args=["approval-groups"]), "Approval groups",
             status=f"{finance_members} member{'s' if finance_members != 1 else ''}"),
        Step("users", "Give employees a login",
             "Employees sign in with their NetSuite e-mail address. Invite everyone at once: each gets an e-mail to "
             "set a password.",
             total > 0 and with_login == total, reverse("expenses:setup_list", args=["users"]), "Users",
             status=f"{with_login} of {total} employees can sign in · {members} users"),
        Step("rules", "Approval rules",
             "Optional: without rules, reports go to the employee's supervisor (then Finance). Add rules for "
             "amounts, departments, transaction types or groups.",
             ApprovalRule.objects.filter(is_active=True).exists(), reverse("expenses:approval_rules"),
             "Approval rules", required=False),
        Step("numbering", "Document numbering",
             "Optional: your own numbers per type, e.g. RB/{subsidiary}/{yy}{mm}/0001.",
             DocumentNumbering.objects.filter(enabled=True).exists(),
             reverse("expenses:setup_list", args=["document-numbering"]), "Document numbering", required=False),
        Step("policy", "Expense policy",
             "Optional: category limits, the cash advance policy, mileage and per diem rates.",
             CategoryLimit.objects.exists() or bool(policy and policy.is_active) or AllowanceRate.objects.exists(),
             reverse("expenses:setup_list", args=["category-limits"]), "Category limits", required=False),
        Step("security", "Security",
             "Optional: require two-factor authentication, password rules and an inactivity timeout.",
             tenant.require_two_factor or tenant.password_complexity or tenant.min_password_length > 8
             or bool(tenant.session_timeout_minutes),
             reverse("tenants:account_settings"), "Account settings", required=False),
    ]
    return out


def progress(request):
    """(done, total) of the required steps for the banner, cached in the session for a few minutes."""
    import time

    tenant = getattr(request, "tenant", None)
    if tenant is None:
        return None
    cached = request.session.get(CACHE_KEY)
    if cached and cached.get("tenant") == tenant.pk and time.time() - cached["at"] < CACHE_SECONDS:
        return cached["done"], cached["total"]
    required = [s for s in steps(tenant) if s.required]
    done = sum(1 for s in required if s.done)
    request.session[CACHE_KEY] = {"tenant": tenant.pk, "at": time.time(), "done": done, "total": len(required)}
    return done, len(required)


def forget_progress(request):
    request.session.pop(CACHE_KEY, None)


# --- invitations -------------------------------------------------------------------------------------
def password_link(user) -> str:
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return settings.PORTAL_BASE_URL + reverse("set_password", args=[uid, token])


def invite_employees(inviter) -> dict:
    """Logins for every active employee with an e-mail and no login: new logins get an invitation e-mail;
    people who already have a login (another account) get access with it. Returns counts."""
    from tenants.context import require_tenant
    from tenants.models import Membership

    from .models import Employee
    from .tasks import enqueue

    from tenants.usage import user_limit_problem

    tenant = require_tenant()
    User = get_user_model()
    created = joined = skipped = 0
    for emp in Employee.objects.filter(is_active=True, user=None).exclude(email=""):
        if user_limit_problem(tenant):          # the plan's user limit is reached
            skipped += 1
            continue
        email = emp.email.lower()
        user = User.objects.filter(email__iexact=email).order_by("pk").first()
        if user is None:
            first, _, last = emp.name.partition(" ")
            user = User.objects.create_user(username=email, email=email, first_name=first, last_name=last)
            user.set_unusable_password()
            user.save(update_fields=["password"])
            created += 1
            new = True
        else:
            joined += 1
            new = False
        Membership.objects.get_or_create(user=user, defaults={"is_active": True})
        Employee.objects.filter(email__iexact=email, user=None).update(user=user)
        enqueue("expenses.onboarding.send_invitation", user.pk, tenant.pk, inviter.pk, new)
    return {"created": created, "joined": joined, "skipped": skipped,
            "limit": user_limit_problem(tenant) if skipped else ""}


def send_invitation(user_id, tenant_id, inviter_id, new_login=True):
    from tenants.models import Tenant

    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    tenant = Tenant.objects.filter(pk=tenant_id).first()
    if user is None or tenant is None or not user.email:
        return "nothing to send"
    inviter = User.objects.filter(pk=inviter_id).first()
    context = {"user": user, "tenant": tenant, "inviter": inviter, "new_login": new_login,
               "link": password_link(user) if new_login else settings.PORTAL_BASE_URL + reverse("login"),
               "days": settings.PASSWORD_RESET_TIMEOUT // 86400}
    from django.utils import translation
    from django.utils.translation import gettext as _

    from tenants.i18n import language_for

    with translation.override(language_for(user, tenant)):
        subject = _("You are invited to %(account)s on ClaimBucket") % {"account": tenant.name}
        msg = EmailMultiAlternatives(subject=subject, body=render_to_string("emails/invitation.txt", context),
                                     from_email=settings.DEFAULT_FROM_EMAIL, to=[user.email])
        msg.attach_alternative(render_to_string("emails/invitation.html", context), "text/html")
    msg.send()
    return "sent"


def send_password_reset(user):
    from django.utils import translation
    from django.utils.translation import gettext as _

    from tenants.i18n import language_for
    from tenants.security import accounts_of

    context = {"user": user, "link": password_link(user), "days": settings.PASSWORD_RESET_TIMEOUT // 86400}
    with translation.override(language_for(user, accounts_of(user).first())):
        msg = EmailMultiAlternatives(subject=_("Set a new password for ClaimBucket"),
                                     body=render_to_string("emails/password_reset.txt", context),
                                     from_email=settings.DEFAULT_FROM_EMAIL, to=[user.email])
    msg.send()
