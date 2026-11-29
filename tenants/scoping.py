"""
Row-level multi-tenancy: one database, a tenant on every account-owned row.

* `TenantOwned` models have a `tenant` column, filled in automatically from the
  active tenant when a row is created.
* `TenantScoped` models reach their tenant through a parent (e.g. a line through
  its report), declared with `TENANT_PATH`.
* `objects` (the default manager) only returns rows of the active tenant.
  `all_tenants` is the unscoped manager for platform-level code (the Django admin
  for superusers, migrations, jobs that loop over accounts).
* Querysets built while no tenant is active (e.g. form and API field choices
  defined when the code is loaded) are *pending*: every copy made later takes the
  tenant active at that moment. Running a pending queryset with no tenant active
  raises NoActiveTenant, so a missing tenant fails loudly instead of leaking data.
* Following a foreign key (report.employee) uses Django's base manager, which is
  not scoped; that is safe because a row only ever points to rows of its own tenant.
"""
from django.db import models
from django.db.models import Q

from .context import get_current_tenant, require_tenant


class TenantQuerySet(models.QuerySet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tenant_pending = False

    def _apply_tenant(self, tenant):
        path = getattr(self.model, "TENANT_PATH", "tenant") or "tenant"
        self.query.add_q(Q(**{f"{path}_id": tenant.pk}))
        self._tenant_pending = False

    def _guard(self):
        """Refuse to run a queryset that was built without a account (see module docstring)."""
        if self._tenant_pending:
            require_tenant()
            raise RuntimeError(
                f"A {self.model.__name__} queryset built without an active account was run directly. "
                "Use a copy made while the account is active (e.g. queryset.all()).")

    def _clone(self):
        clone = super()._clone()
        clone._tenant_pending = self._tenant_pending
        if clone._tenant_pending:
            tenant = get_current_tenant()
            if tenant is not None:
                clone._apply_tenant(tenant)
        return clone

    # Every way of running SQL goes through one of these.
    def _fetch_all(self):
        self._guard()
        return super()._fetch_all()

    def iterator(self, *args, **kwargs):
        self._guard()
        return super().iterator(*args, **kwargs)

    def count(self):
        self._guard()
        return super().count()

    def exists(self):
        self._guard()
        return super().exists()

    def aggregate(self, *args, **kwargs):
        self._guard()
        return super().aggregate(*args, **kwargs)

    def update(self, **kwargs):
        self._guard()
        return super().update(**kwargs)

    def _update(self, values):
        self._guard()
        return super()._update(values)

    def delete(self):
        self._guard()
        return super().delete()

    def explain(self, *args, **kwargs):
        self._guard()
        return super().explain(*args, **kwargs)

    def resolve_expression(self, *args, **kwargs):   # used as a subquery: pk__in=queryset
        self._guard()
        return super().resolve_expression(*args, **kwargs)


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    def get_queryset(self):
        qs = super().get_queryset()
        tenant = get_current_tenant()
        if tenant is not None:
            qs._apply_tenant(tenant)
        else:
            qs._tenant_pending = True
        return qs


class TenantOwned(models.Model):
    TENANT_PATH = "tenant"
    TENANT_REQUIRED = True

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="+", editable=False,
                               verbose_name="account")

    objects = TenantManager()
    all_tenants = models.Manager()

    class Meta:
        abstract = True
        base_manager_name = "all_tenants"

    def save(self, *args, **kwargs):
        if self.tenant_id is None:
            tenant = get_current_tenant()
            if tenant is None and self.TENANT_REQUIRED:
                require_tenant()
            self.tenant = tenant
        super().save(*args, **kwargs)


class TenantScoped(models.Model):
    """Reaches its tenant through a parent; set TENANT_PATH, e.g. 'report__tenant'."""

    TENANT_PATH = ""

    objects = TenantManager()
    all_tenants = models.Manager()

    class Meta:
        abstract = True
        base_manager_name = "all_tenants"
