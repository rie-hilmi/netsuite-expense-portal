import json

from django import template

register = template.Library()


@register.filter
def pretty_json(value):
    """Indented JSON for display; strings that already hold JSON are re-indented."""
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


@register.filter
def person(user):
    """{{ some_user|person }} – NetSuite employee name, else full name, else username."""
    from expenses.services import display_name

    return display_name(user)
