"""The active account's NetSuite settings (see NetSuiteConnection.as_config)."""
from .context import require_tenant


def ns_config() -> dict:
    return require_tenant().netsuite.as_config()
