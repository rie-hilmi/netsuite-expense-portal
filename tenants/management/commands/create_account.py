from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.text import slugify

from tenants.context import tenant_context
from tenants.models import Membership, Tenant


class Command(BaseCommand):
    help = "Create a account (tenant) and its first administrator. NetSuite is set up afterwards in the portal."

    def add_arguments(self, parser):
        parser.add_argument("name", help="Account name, e.g. 'Acme Indonesia'.")
        parser.add_argument("--slug", help="Short code (default: from the name).")
        parser.add_argument("--admin-email", required=True, help="E-mail of the account's first administrator.")
        parser.add_argument("--admin-password", help="Password for a new login (omit to set it later).")

    @transaction.atomic
    def handle(self, *args, **o):
        slug = o["slug"] or slugify(o["name"])[:50]
        if Tenant.objects.filter(slug=slug).exists():
            raise CommandError(f"A account with slug '{slug}' already exists.")
        tenant = Tenant.objects.create(name=o["name"], slug=slug)
        User = get_user_model()
        email = o["admin_email"].strip().lower()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            user = User(username=email, email=email)
            if o["admin_password"]:
                user.set_password(o["admin_password"])
            else:
                user.set_unusable_password()
            user.save()
        with tenant_context(tenant):
            Membership.objects.create(user=user, is_admin=True)
        self.stdout.write(self.style.SUCCESS(
            f"Created '{tenant.name}' ({slug}). Administrator: {email}. "
            "Log in and open Setup → NetSuite connection."))
