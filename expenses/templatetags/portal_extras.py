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


@register.filter
def comment_text(comment):
    """The comment's text, escaped, with the people it tags (@Name) highlighted."""
    import re

    from django.utils.html import escape, format_html
    from django.utils.safestring import mark_safe

    from expenses.services import display_name

    text = escape(comment.text)
    names = sorted({display_name(u) for u in comment.mentions.all()}, key=len, reverse=True)
    if not names:
        return text
    pattern = re.compile("|".join(re.escape("@" + escape(n)) for n in names))
    return mark_safe(pattern.sub(lambda m: format_html('<span class="mention">{}</span>', mark_safe(m.group(0))), text))
