"""
Corporate cards: statement import (Setup → Card transactions → Import statement) and adding charges to
expense reports (Expense → Card transactions, and the API). Shared by web and API.

* A charge goes to the card holder found by the card's last 4 digits (Setup → Corporate cards).
* Adding charges to a report creates one line each: date, currency and amount come from the charge and cannot
  be changed (ExpenseLine.save); the line is marked paid by the company (NetSuite: Non-reimbursable), so it is
  not reimbursed. Removing the line (or deleting the draft) makes the charge available again.
* Refunds and payments (zero or negative amounts) are imported as excluded.
"""
import csv
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from .models import CardTransaction, CorporateCard, Currency, ExpenseLine, ExpenseReport, ExpenseTransactionType

DATE_FORMATS = {"ymd": "%Y-%m-%d", "dmy": "%d/%m/%Y", "mdy": "%m/%d/%Y"}
COLUMNS = {   # recognised header names (lower case)
    "date": ("date", "transaction date", "trans date", "posting date", "tanggal"),
    "merchant": ("merchant", "description", "payee", "details", "keterangan"),
    "amount": ("amount", "debit", "jumlah", "nominal"),
    "currency": ("currency", "ccy", "mata uang"),
    "card": ("card", "card number", "card no", "last4", "last 4", "kartu"),
    "reference": ("reference", "transaction id", "id", "ref", "referensi"),
}


def _column(header, wanted):
    names = [h.strip().lower() for h in header]
    for candidate in COLUMNS[wanted]:
        if candidate in names:
            return names.index(candidate)
    return None


def _amount(text):
    text = (text or "").strip().replace(" ", "")
    if re.fullmatch(r"-?[\d.]+,\d{1,2}", text):          # 1.234,50
        text = text.replace(".", "").replace(",", ".")
    else:                                                  # 1,234.50
        text = text.replace(",", "")
    if text.startswith("(") and text.endswith(")"):       # (12.00) = credit
        text = "-" + text[1:-1]
    return Decimal(text)


def import_statement(file, user, date_format="ymd", default_currency=None):
    """Read a CSV statement. Returns {"imported", "duplicates", "unknown_card", "excluded", "errors": [..]}."""
    raw = file.read()
    text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        raise ValidationError(_("The file is empty."))
    header, body = rows[0], rows[1:]
    cols = {name: _column(header, name) for name in COLUMNS}
    missing = [name for name in ("date", "merchant", "amount") if cols[name] is None]
    if missing:
        raise ValidationError(_("Columns not found: %(names)s. The first row must name the columns, e.g. Date, "
                                "Merchant, Amount, Currency, Card, Reference.") % {"names": ", ".join(missing)})
    if cols["currency"] is None and default_currency is None:
        raise ValidationError(_("The file has no Currency column: choose the currency."))
    cards = {c.last4: c for c in CorporateCard.objects.filter(is_active=True).select_related("employee")}
    currencies = {c.symbol.upper(): c for c in Currency.objects.all()}
    result = {"imported": 0, "duplicates": 0, "unknown_card": 0, "excluded": 0, "errors": []}
    for n, row in enumerate(body, start=2):
        if not any(cell.strip() for cell in row):
            continue

        def cell(name):
            index = cols[name]
            return row[index].strip() if index is not None and index < len(row) else ""

        try:
            day = datetime.strptime(cell("date"), DATE_FORMATS[date_format]).date()
            amount = _amount(cell("amount"))
        except (ValueError, InvalidOperation):
            result["errors"].append(_("Row %(n)s: the date or amount cannot be read.") % {"n": n})
            continue
        currency = currencies.get(cell("currency").upper()) if cols["currency"] is not None and cell("currency") \
            else default_currency
        if currency is None:
            result["errors"].append(_("Row %(n)s: unknown currency %(c)s.") % {"n": n, "c": cell("currency")})
            continue
        digits = re.sub(r"\D", "", cell("card"))
        card = cards.get(digits[-4:]) if len(digits) >= 4 else None
        reference = cell("reference")[:100]
        if reference and CardTransaction.objects.filter(reference=reference).exists():
            result["duplicates"] += 1
            continue
        try:
            with transaction.atomic():
                CardTransaction.objects.create(
                    card=card, employee=card.employee if card else None, transaction_date=day,
                    merchant=cell("merchant")[:255] or "–", amount=amount, currency=currency, reference=reference,
                    excluded=amount <= 0, imported_by=user)
        except IntegrityError:
            result["duplicates"] += 1
            continue
        result["imported"] += 1
        result["unknown_card"] += card is None
        result["excluded"] += amount <= 0
    return result


def open_for(user):
    """Charges the user can add to reports: their own cards' (and those of people they enter for)."""
    from .services import enterable_employees

    return CardTransaction.objects.filter(employee__in=enterable_employees(user), line=None, excluded=False) \
        .select_related("currency", "card", "employee__subsidiary").order_by("transaction_date", "pk")


def add_to_report(user, transactions, category, report=None, purpose=""):
    """Add open charges (of one employee record) to a draft report, or to a new one. Returns the report."""
    from . import services
    from .rates import lookup

    transactions = list(transactions)
    if not transactions:
        raise ValidationError(_("Choose at least one card transaction."))
    employees = {t.employee_id for t in transactions}
    if len(employees) != 1 or None in employees:
        raise ValidationError(_("Choose transactions of one card holder at a time."))
    employee = transactions[0].employee
    if not services.acts_for(user, employee):
        raise ValidationError(_("You cannot enter expenses for %(name)s.") % {"name": employee.name})
    if any(t.line_id or t.excluded for t in transactions):
        raise ValidationError(_("Some of these transactions are already on a report."))
    with transaction.atomic():
        if report is None:
            report = ExpenseReport(employee=employee, entered_by=user, transaction_type=ExpenseTransactionType.default(),
                                   purpose=purpose or _("Corporate card expenses"))
            report.apply_employee_segments()
            report.save()
        elif report.employee_id != employee.pk or not services.can_edit(user, report):
            raise ValidationError(_("Choose one of the card holder's draft reports."))
        elif report.is_cash_advance or report.is_settlement:
            raise ValidationError(_("Card charges go on an expense report, not on a Cash Advance or its settlement."))
        base = report.currency
        for t in CardTransaction.objects.select_for_update().filter(pk__in=[t.pk for t in transactions]):
            if t.line_id:
                raise ValidationError(_("Some of these transactions are already on a report."))
            rate = lookup(t.currency, base, t.transaction_date).rate or Decimal("1")
            line = ExpenseLine(report=report, category=category, memo=t.merchant[:999], expense_date=t.transaction_date,
                               currency=t.currency, amount=t.amount, exchange_rate=rate)
            line._pending_card = t
            line.save()
            t.line = line
            t.save(update_fields=["line"])
    return report
