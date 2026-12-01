"""
Document numbering (Setup → Document numbering), like NetSuite's Auto-Generated Numbers.

Each document type (Reimbursement, Petty Cash, Cash Advance, Settlement) can have a
prefix, a suffix and a minimum number of digits. Prefix and suffix are text with
parameters in curly braces:

    {subsidiary} {department} {class} {location}   the record's "Document number prefix"
    {yyyy} {yy} {mm} {dd}                           the report date

The parameters used also decide when the counter restarts at 1: every new year with
{yyyy}/{yy}, every month with {mm}, every day with {dd}, and a separate counter for each
subsidiary/department/class/location prefix. Counters are kept per rendered prefix and
suffix, so document types sharing a prefix share a counter and numbers never repeat.
"""
import re
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction

SEGMENT_PARAMETERS = {"subsidiary": "subsidiary", "department": "department", "class": "ns_class",
                      "location": "location"}
DATE_PARAMETERS = ("yyyy", "yy", "mm", "dd")
PARAMETERS = (*SEGMENT_PARAMETERS, *DATE_PARAMETERS)
VALID_LIST = ", ".join(f"{{{p}}}" for p in PARAMETERS)

_TOKEN = re.compile(r"\{([^{}]*)\}")


def template_errors(text: str) -> list[str]:
    """Problems in a prefix or suffix: unknown parameters and unbalanced braces."""
    errors = [f"{{{name}}} is invalid. Valid parameters are: {VALID_LIST}."
              for name in dict.fromkeys(_TOKEN.findall(text or "")) if name not in PARAMETERS]
    if "{" in _TOKEN.sub("", text or "") or "}" in _TOKEN.sub("", text or ""):
        errors.append(f"Curly braces are only used around a parameter. Valid parameters are: {VALID_LIST}.")
    return errors


def validate_template(text: str):
    errors = template_errors(text)
    if errors:
        raise ValidationError(errors)


def parameters_in(*texts) -> set[str]:
    return {name for text in texts for name in _TOKEN.findall(text or "") if name in PARAMETERS}


def segment_prefix(obj) -> str:
    return (getattr(obj, "doc_number_prefix", "") or "") if obj is not None else ""


def render(text: str, values: dict) -> str:
    return _TOKEN.sub(lambda m: values.get(m.group(1), m.group(0)), text or "")


def values_for(report) -> dict:
    """Parameter values for a report: segment prefixes (following the employee) and the report date."""
    emp = report.employee
    day = report.tran_date
    values = {"yyyy": f"{day:%Y}", "yy": f"{day:%y}", "mm": f"{day:%m}", "dd": f"{day:%d}"}
    for name, attr in SEGMENT_PARAMETERS.items():
        values[name] = segment_prefix(getattr(report, attr) or getattr(emp, attr))
    return values


def period_key(used: set, day) -> str:
    """When the counter restarts: the finest date parameter used (a month restarts every month, every year)."""
    if "dd" in used:
        return f"{day:%Y-%m-%d}"
    if "mm" in used:
        return f"{day:%Y-%m}"
    if used & {"yyyy", "yy"}:
        return f"{day:%Y}"
    return ""


def restart_description(prefix: str, suffix: str) -> str:
    """Plain words for the list and the form, e.g. 'Every month; separately per subsidiary'."""
    used = parameters_in(prefix, suffix)
    parts = []
    if "dd" in used:
        parts.append("Every day")
    elif "mm" in used:
        parts.append("Every month")
    elif used & {"yyyy", "yy"}:
        parts.append("Every year")
    segments = [n for n in SEGMENT_PARAMETERS if n in used]
    if segments:
        parts.append("separately per " + ", ".join(segments))
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] if text else "Never"


def document_type(report) -> str:
    """Which numbering applies: settlement, or the transaction type's kind (reimbursement when none)."""
    if report.is_settlement:
        return "settlement"
    kind = report.transaction_type.kind if report.transaction_type_id else ""
    return kind or "reimbursement"


@dataclass
class Format:
    prefix: str
    suffix: str
    key: str
    digits: int


def format_for(report):
    """The rendered prefix/suffix and counter key for a report, or None when its type's numbering is not in use."""
    from .models import DocumentNumbering

    config = DocumentNumbering.objects.filter(document_type=document_type(report), enabled=True).first()
    if config is None:
        return None
    values = values_for(report)
    prefix, suffix = render(config.prefix, values), render(config.suffix, values)
    period = period_key(parameters_in(config.prefix, config.suffix), report.tran_date)
    return Format(prefix, suffix, "\x1f".join((prefix, suffix, period))[:255], config.min_digits)


def _matches(number: str, fmt: Format) -> bool:
    if not (number.startswith(fmt.prefix) and number.endswith(fmt.suffix)):
        return False
    middle = number[len(fmt.prefix):len(number) - len(fmt.suffix) if fmt.suffix else None]
    return middle.isdigit()


def next_number(fmt: Format, exclude_pk=None) -> str:
    """Take the next number of the format's counter (locked, so parallel saves never get the same one)."""
    from .models import DocumentNumberSequence, ExpenseReport

    with transaction.atomic():
        seq, _ = DocumentNumberSequence.objects.select_for_update().get_or_create(key=fmt.key)
        while True:
            seq.last_number += 1
            number = f"{fmt.prefix}{seq.last_number:0{fmt.digits}d}{fmt.suffix}"
            taken = ExpenseReport.objects.filter(document_number=number)
            if exclude_pk:
                taken = taken.exclude(pk=exclude_pk)
            if not taken.exists():   # e.g. {mm} without a year, or a changed setup: skip numbers in use
                break
        seq.save(update_fields=["last_number"])
    return number


def assign(report) -> bool:
    """
    Give the report its document number (called when it is saved).
    New reports get one, like NetSuite on the first save. A draft that was never
    submitted is renumbered if its type, date or segments now call for another prefix
    or suffix; once submitted, the number never changes. Returns True if it changed.
    """
    if report.pk and (report.submitted_at or report.status != report.Status.DRAFT):
        return False
    fmt = format_for(report)
    if fmt is None or (report.document_number and _matches(report.document_number, fmt)):
        return False
    report.document_number = next_number(fmt, exclude_pk=report.pk)
    return True


def example(config, sample=None) -> str:
    """How a number of this setup looks, with this account's first prefixes and today's date."""
    from django.utils import timezone

    values = dict(sample or sample_values())
    day = timezone.localdate()
    values.update({"yyyy": f"{day:%Y}", "yy": f"{day:%y}", "mm": f"{day:%m}", "dd": f"{day:%d}"})
    return f"{render(config.prefix, values)}{1:0{config.min_digits}d}{render(config.suffix, values)}"


def sample_values() -> dict:
    """A real prefix per segment for examples (the first record that has one), else a placeholder."""
    from .models import Department, Location, NsClass, Subsidiary

    values = {}
    for name, model in (("subsidiary", Subsidiary), ("department", Department), ("class", NsClass),
                        ("location", Location)):
        first = model.objects.filter(is_active=True).exclude(doc_number_prefix="").order_by("name").first()
        values[name] = first.doc_number_prefix if first else name[:3].upper()
    return values
