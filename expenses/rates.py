"""Exchange rates from NetSuite (CurrencyRate), used to pre-fill expense lines."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .models import Currency, CurrencyRate

QUANT = Decimal("0.00000001")  # ExpenseLine.exchange_rate has 8 decimals


@dataclass
class RateResult:
    rate: Decimal | None
    effective_date: date | None = None
    source: str = ""  # "same currency", "netsuite", "netsuite (inverse)", or "" when not found


def lookup(currency: Currency, base: Currency | None, on: date) -> RateResult:
    """Rate to convert 1 `currency` into `base` on date `on` (latest rate effective on or before it)."""
    if base is None or currency is None:
        return RateResult(None)
    if currency.pk == base.pk:
        return RateResult(Decimal("1"), on, "same currency")
    direct = (CurrencyRate.objects.filter(base_currency=base, currency=currency, effective_date__lte=on)
              .order_by("-effective_date").first())
    if direct:
        return RateResult(direct.rate.quantize(QUANT), direct.effective_date, "netsuite")
    inverse = (CurrencyRate.objects.filter(base_currency=currency, currency=base, effective_date__lte=on)
               .order_by("-effective_date").first())
    if inverse and inverse.rate:
        return RateResult((Decimal("1") / inverse.rate).quantize(QUANT), inverse.effective_date,
                          "netsuite (inverse)")
    return RateResult(None)


def base_currency_for(report) -> Currency | None:
    return report.currency or (report.employee.currency if report.employee_id else None)
