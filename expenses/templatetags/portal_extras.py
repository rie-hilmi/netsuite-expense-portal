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
