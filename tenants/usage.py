"""
Usage per account and month (the basis for billing; Django admin → Usage by month).

Active users: people who worked in the account that month – entered, submitted, approved or
commented on a report there, or opened the account (Membership.last_used_at). Someone who
belongs to several accounts counts in each account they worked in, not in all of them.
"""
from datetime import date, datetime, time

from django.db.models import Q
from django.utils import timezone


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_range(month: date):
    start = month_start(month)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    tz = timezone.get_current_timezone()
    return (timezone.make_aware(datetime.combine(start, time.min), tz),
            timezone.make_aware(datetime.combine(end, time.min), tz))


def compute(tenant, month: date) -> dict:
    from expenses.models import ExpenseReport, ReportApprovalStep, ReportComment

    from .context import tenant_context
    from .models import Membership

    start, end = month_range(month)
    with tenant_context(tenant):
        reports = ExpenseReport.objects.all()
        created = reports.filter(created_at__gte=start, created_at__lt=end)
        submitted = reports.filter(submitted_at__gte=start, submitted_at__lt=end)
        users = set(created.exclude(entered_by=None).values_list("entered_by", flat=True))
        users |= set(submitted.exclude(employee__user=None).values_list("employee__user", flat=True))
        users |= set(ReportApprovalStep.objects.filter(acted_at__gte=start, acted_at__lt=end)
                     .exclude(acted_by=None).values_list("acted_by", flat=True))
        users |= set(reports.filter(approved_at__gte=start, approved_at__lt=end).exclude(approved_by=None)
                     .values_list("approved_by", flat=True))
        users |= set(ReportComment.objects.filter(created_at__gte=start, created_at__lt=end)
                     .exclude(author=None).values_list("author", flat=True))
        memberships = Membership.objects.filter(is_active=True)
        users |= set(memberships.filter(last_used_at__gte=start, last_used_at__lt=end).values_list("user", flat=True))
        members = set(memberships.values_list("user", flat=True))
        return {
            "active_users": len(users & members) + len(users - members),   # everyone who worked here
            "members": len(members),
            "reports_created": created.count(),
            "reports_submitted": submitted.count(),
            "reports_approved": reports.filter(approved_at__gte=start, approved_at__lt=end).count(),
            "reports_posted": reports.filter(synced_at__gte=start, synced_at__lt=end)
            .filter(Q(sync_status="sent") | Q(sync_status="deleted")).count(),
        }


def record(tenant, month: date | None = None):
    """Store (or update) the account's usage for a month (default: this month)."""
    from .models import UsageMonth

    month = month_start(month or timezone.localdate())
    figures = compute(tenant, month)
    plan = tenant.plan
    figures.update(plan_name=plan.name if plan else "", currency=plan.currency if plan else "",
                   estimated_bill=plan.bill(figures["active_users"]) if plan else None)
    usage, _ = UsageMonth.objects.update_or_create(tenant=tenant, month=month, defaults=figures)
    return usage


def record_all(month: date | None = None) -> int:
    from .models import Tenant

    count = 0
    for tenant in Tenant.objects.filter(is_active=True):
        record(tenant, month)
        count += 1
    return count


def user_limit_problem(tenant, adding=1) -> str:
    """Why adding users would go over the plan's limit, or ''."""
    from .models import Membership

    plan = tenant.plan
    if plan is None or not plan.max_users:
        return ""
    current = Membership.all_tenants.filter(tenant=tenant, is_active=True).count()
    if current + adding > plan.max_users:
        return (f"The {plan.name} plan allows {plan.max_users} users and {tenant.name} has {current}. "
                "Deactivate someone or ask us to change the plan.")
    return ""
