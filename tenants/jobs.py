"""
Background work per account.

* `run_in_tenant` is what the queue runs: it activates the account, then calls the job.
* `per_tenant` makes a scheduled job run once for each active account when it is
  started without one (the scheduler), or just for the active account otherwise.
"""
import functools
import logging

from django.utils.module_loading import import_string

from .context import get_current_tenant, tenant_context

logger = logging.getLogger("tenants")


def run_in_tenant(tenant_id, func_path, *args, **kwargs):
    from .models import Tenant

    tenant = Tenant.objects.filter(pk=tenant_id, is_active=True).first()
    if tenant is None:
        return "skipped: account inactive or deleted"
    from .audit import reset_source, set_source

    token = set_source("job")
    try:
        with tenant_context(tenant):
            return import_string(func_path)(*args, **kwargs)
    finally:
        reset_source(token)


def per_tenant(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if get_current_tenant() is not None:
            return func(*args, **kwargs)
        from .models import Tenant

        from .audit import reset_source, set_source

        token = set_source("job")
        results = []
        for tenant in Tenant.objects.filter(is_active=True):
            with tenant_context(tenant):
                try:
                    results.append(f"{tenant.slug}: {func(*args, **kwargs)}")
                except Exception as exc:  # one account's failure must not stop the others
                    logger.exception("%s failed for %s", func.__name__, tenant.slug)
                    results.append(f"{tenant.slug}: failed ({exc})")
        reset_source(token)
        return "; ".join(results) or "no accounts"
    return wrapper
