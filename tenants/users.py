from django.contrib.auth import get_user_model

from .context import require_tenant


def company_users(active_only=True):
    """Logins that are active members of the active company (for pickers: approvers, delegates, …)."""
    qs = get_user_model().objects.filter(memberships__tenant=require_tenant(), memberships__is_active=True)
    if active_only:
        qs = qs.filter(is_active=True)
    return qs.distinct()
