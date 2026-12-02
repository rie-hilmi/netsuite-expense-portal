"""
Date and amount formats per subsidiary (Setup → NetSuite data → Subsidiaries).

A subsidiary can set its own date format and number format; empty fields
follow the person's language (Django's locale formats). The formats apply to
everything rendered while that subsidiary is active: pages (the subsidiary
the person works in, see employee_context.py) and e-mails (the report's
subsidiary). Form inputs are not affected: dates are entered with the
browser's date picker and amounts with a dot as the decimal separator.

How: django.utils.formats.get_format is wrapped once (install()); while a
subsidiary is active (use() / the middleware), its formats win over the
locale's. Explicit formats in templates (|date:"j M Y") stay as written.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from django.utils import formats

DATE_FORMATS = [
    ("d/m/Y", "DD/MM/YYYY (31/12/2026)"),
    ("m/d/Y", "MM/DD/YYYY (12/31/2026)"),
    ("Y-m-d", "YYYY-MM-DD (2026-12-31)"),
    ("d.m.Y", "DD.MM.YYYY (31.12.2026)"),
    ("d-m-Y", "DD-MM-YYYY (31-12-2026)"),
    ("d M Y", "DD Mon YYYY (31 Dec 2026)"),
    ("M j, Y", "Mon D, YYYY (Dec 31, 2026)"),
]
# key: (decimal separator, thousand separator)
NUMBER_FORMATS = {
    "1,234.56": (".", ","),
    "1.234,56": (",", "."),
    "1 234,56": (",", " "),
    "1'234.56": (".", "'"),
}
NUMBER_FORMAT_CHOICES = [(key, key) for key in NUMBER_FORMATS]

_active = ContextVar("subsidiary_formats", default=None)
_original = formats.get_format


def overrides(subsidiary) -> dict:
    """The format settings a subsidiary sets ({} when it follows the language)."""
    if subsidiary is None:
        return {}
    result = {}
    if subsidiary.date_format:
        result.update(DATE_FORMAT=subsidiary.date_format, SHORT_DATE_FORMAT=subsidiary.date_format,
                      DATETIME_FORMAT=f"{subsidiary.date_format} H:i",
                      SHORT_DATETIME_FORMAT=f"{subsidiary.date_format} H:i")
    if subsidiary.number_format in NUMBER_FORMATS:
        decimal, thousand = NUMBER_FORMATS[subsidiary.number_format]
        result.update(DECIMAL_SEPARATOR=decimal, THOUSAND_SEPARATOR=thousand, NUMBER_GROUPING=3)
    return result


def get_format(format_type, lang=None, use_l10n=None):
    active = _active.get()
    if active and format_type in active:
        return active[format_type]
    return _original(format_type, lang, use_l10n)


def install():
    """Called once from ExpensesConfig.ready()."""
    formats.get_format = get_format


@contextmanager
def use(subsidiary):
    token = _active.set(overrides(subsidiary) or None)
    try:
        yield
    finally:
        _active.reset(token)


def separators() -> tuple:
    """(decimal, thousand) in effect now: for amounts formatted in the browser."""
    return formats.get_format("DECIMAL_SEPARATOR"), formats.get_format("THOUSAND_SEPARATOR")


class SubsidiaryFormatMiddleware:
    """Applies the formats of the subsidiary the person works in (after ActiveEmployeeMiddleware)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        employee = getattr(request, "employee", None)
        subsidiary = employee.subsidiary if employee is not None and employee.subsidiary_id else None
        if subsidiary is None:
            return self.get_response(request)
        with use(subsidiary):
            response = self.get_response(request)
            if hasattr(response, "render") and not getattr(response, "is_rendered", True):
                response.render()   # TemplateResponse renders after the middleware: keep the formats
            return response
