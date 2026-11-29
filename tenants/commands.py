"""Helpers for management commands that work per company (--company <slug>, default: all)."""
from django.core.management.base import CommandError


def add_company_argument(parser):
    parser.add_argument("--company", help="Company slug (default: every active company).")


def companies(options):
    from .models import Tenant

    qs = Tenant.objects.filter(is_active=True)
    if options.get("company"):
        qs = Tenant.objects.filter(slug=options["company"])
        if not qs.exists():
            raise CommandError(f"No company with slug '{options['company']}'.")
    return list(qs)
