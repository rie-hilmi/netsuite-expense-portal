"""
Test helpers: every test runs inside a account, as every request and job does.

* TenantTestCase creates "Test Company", activates it for the whole test (setUp,
  the test, tearDown) and makes every login created during the test a member.
* grant_permissions / grant give a user permissions through a account role (the
  only way permissions work: Django's own user permissions are not used).
"""
import functools

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db.models.signals import post_save
from django.test import TestCase

from netsuite import client as ns_client

from .context import _current, _role, tenant_context
from .models import Membership, Tenant, TenantRole

AUTO_MEMBER_UID = "tenants-testing-auto-member"


def grant_permissions(user, *permissions):
    """Add Permission objects to the user's personal test role in the active account."""
    membership, _ = Membership.objects.get_or_create(user=user)
    role, _ = TenantRole.objects.get_or_create(name=f"Test role {user.pk}")
    role.permissions.add(*permissions)
    membership.roles.add(role)
    for attr in [a for a in vars(user) if a.startswith("_tenant_perm_cache_")]:
        delattr(user, attr)
    return user


def restrict(user, restriction, *segments):
    """Set the restriction of the user's personal test role, e.g. restrict(u, "none")."""
    membership, _ = Membership.objects.get_or_create(user=user)
    role, _ = TenantRole.objects.get_or_create(name=f"Test role {user.pk}")
    role.restriction = restriction
    role.restrict_department = "department" in segments
    role.restrict_class = "ns_class" in segments
    role.restrict_location = "location" in segments
    role.save()
    membership.roles.add(role)
    fresh = get_user_model().objects.get(pk=user.pk)
    return fresh


def grant(user, *codenames):
    """grant_permissions by codename; returns a fresh user object."""
    grant_permissions(user, *Permission.objects.filter(codename__in=codenames))
    return get_user_model().objects.get(pk=user.pk)


def with_netsuite(**settings):
    """Test-method decorator: run with these NetSuite connection settings (see set_netsuite)."""
    def decorate(test):
        @functools.wraps(test)
        def wrapper(self, *args, **kwargs):
            self.set_netsuite(**settings)
            return test(self, *args, **kwargs)
        return wrapper
    return decorate


def switch(client, tenant, role="admin"):
    """Choose a account and role for a logged-in test client (like the 'Change role' page)."""
    resp = client.post("/switch-role/", {"choice": f"{tenant.pk}:{role}"})
    assert resp.status_code == 302, f"cannot switch to {tenant}:{role}"
    return resp


class TenantTestCase(TestCase):
    tenant_name = "Test Company"
    tenant_slug = "test"
    netsuite = {}    # NetSuite connection settings for every test of the class (see set_netsuite)

    def set_netsuite(self, inbound_token=None, **fields):
        """Change the test account's NetSuite connection, e.g. sync_on_approve=False, inbound_token="t"."""
        from .models import hash_token

        conn = self.tenant.netsuite
        for name, value in fields.items():
            setattr(conn, name, value)
        if inbound_token is not None:
            conn.inbound_token_hash = hash_token(inbound_token) if inbound_token else ""
        conn.save()

    def _callSetUp(self):
        import shutil
        import tempfile

        media = tempfile.mkdtemp(prefix="test-media-")       # uploads never touch the real media folder
        override = self.settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        self.addCleanup(override.disable)
        ns_client.reset_clients()
        self.tenant = Tenant.objects.create(name=self.tenant_name, slug=self.tenant_slug)
        tokens = (_current.set(self.tenant), _role.set(None))
        self.addCleanup(_current.reset, tokens[0])
        self.addCleanup(_role.reset, tokens[1])

        def auto_member(sender, instance, created, **kwargs):
            from .context import get_current_tenant

            tenant = get_current_tenant()     # the account active where the login was created
            if created and tenant is not None:
                Membership.all_tenants.get_or_create(tenant=tenant, user=instance)

        post_save.connect(auto_member, sender=get_user_model(), dispatch_uid=AUTO_MEMBER_UID, weak=False)
        self.addCleanup(post_save.disconnect, sender=get_user_model(), dispatch_uid=AUTO_MEMBER_UID)
        if self.netsuite:
            self.set_netsuite(**self.netsuite)
        super()._callSetUp()

    def other_account(self, name="Other Company", slug="other"):
        """A second account, e.g. to check that its data stays invisible."""
        return Tenant.objects.create(name=name, slug=slug)


__all__ = ["TenantTestCase", "grant", "grant_permissions", "restrict", "tenant_context", "with_netsuite", "switch"]
