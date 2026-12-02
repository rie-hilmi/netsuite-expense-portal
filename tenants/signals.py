from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import NetSuiteConnection, Tenant


@receiver(post_save, sender=Tenant)
def set_up_new_account(sender, instance, created, raw=False, **kwargs):
    """Every account starts with a NetSuite connection (demo mode) and a Finance approval group."""
    if not created or raw:
        return
    from expenses.models import ApprovalGroup, DocumentNumbering

    from .context import tenant_context

    NetSuiteConnection.objects.get_or_create(tenant=instance)
    with tenant_context(instance):
        if ApprovalGroup.finance() is None:
            ApprovalGroup.objects.create(
                name="Finance", is_finance=True,
                description="Approves 'Finance' steps and reports whose approver is not available.")
        DocumentNumbering.ensure_all()
        from expenses.searches import ensure_ready_made
        ensure_ready_made()


from django.contrib.auth.signals import user_logged_in  # noqa: E402


@receiver(user_logged_in)
def record_sign_in(sender, request, user, **kwargs):
    """A completed web or admin sign-in clears the lockout count for that e-mail (tenants/lockout.py)."""
    from . import lockout

    stage = "sso" if request is not None and getattr(request, "_sso_login", False) else "password"
    lockout.record(request, user.email or user.get_username(), True, stage=stage)
