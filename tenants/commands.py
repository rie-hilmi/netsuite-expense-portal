"""Helpers for management commands that work per account (--account <slug>, default: all)."""
from django.core.management.base import CommandError


def add_account_argument(parser):
    parser.add_argument("--account", help="Account slug (default: every active account).")


def accounts(options):
    from .models import Tenant

    qs = Tenant.objects.filter(is_active=True)
    if options.get("account"):
        qs = Tenant.objects.filter(slug=options["account"])
        if not qs.exists():
            raise CommandError(f"No account with slug '{options['account']}'.")
    return list(qs)
