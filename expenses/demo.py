"""
Demo approval routing (load_demo_data): approvers, approval groups and a set of
rules covering every transaction type, department and subsidiary.

Re-running resets the demo rules (matched by name) to these definitions.
Rules added by hand are left alone.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model

from .models import (
    ApprovalGroup, ApprovalRule, ApprovalRuleStep, ApproverType, Department, Employee, ExpenseTransactionType,
    DocumentNumbering, Location, NsClass, Subsidiary,
)

PASSWORD = "demo1234"

# username, first name, last name, email
APPROVERS = [
    ("cfo", "Carla", "Wijaya (CFO)", "cfo@example.com"),
    ("sales_director", "Dewi", "Santoso (Sales Director)", "sales.director@example.com"),
    ("eng_lead", "Eka", "Pratama (Engineering Lead)", "eng.lead@example.com"),
    ("treasury", "Tara", "Halim (Treasury)", "treasury@example.com"),
    ("country_manager", "Budi", "Hartono (Country Manager ID)", "country.manager@example.com"),
]

GROUPS = {
    "Finance Controllers": ("Second approval for large claims", ["finance"]),
    "Treasury": ("Checks cash advances and returned money", ["treasury", "finance"]),
    "Sales Leadership": ("Sales director and deputies", ["sales_director"]),
    "Engineering Leads": ("Engineering team leads", ["eng_lead"]),
}


# Short names used in the definitions below -> login e-mail
EMAILS = {u: e for u, _, _, e in APPROVERS} | {"finance": "finance@example.com", "engineer": "engineer@example.com"}


def demo_login(email, first="", last="", roles=(), is_admin=False):
    """A demo login (password demo1234), member of the active account with the given roles."""
    from tenants.models import Membership, TenantRole

    User = get_user_model()
    user, created = User.objects.get_or_create(email=email, defaults={
        "username": email, "first_name": first, "last_name": last})
    if created:
        user.set_password(PASSWORD)
        user.save()
    membership, _ = Membership.objects.get_or_create(user=user, defaults={"is_admin": is_admin})
    if is_admin and not membership.is_admin:
        membership.is_admin = True
        membership.save(update_fields=["is_admin"])
    membership.roles.add(*TenantRole.objects.filter(name__in=roles))
    return user


def _s(kind, **kw):
    return {"approver_type": kind, **kw}


SUP, PERSON, GROUP, FIN = ApproverType.SUPERVISOR, ApproverType.PERSON, ApproverType.GROUP, ApproverType.FINANCE


def rule_definitions():
    """(priority, name, conditions, steps, description). Specific rules first; the default catches the rest."""
    parent, indo = "Parent Company", "Indonesia Operations"
    return [
        # --- Cash Advance --------------------------------------------------------
        (10, "Cash Advance settlements", {"type": "cash_advance", "settlement": "only"},
         [_s(SUP), _s(GROUP, group="Treasury")],
         "Every settlement: the supervisor confirms the actual spending, Treasury checks the money returned or due."),
        (20, "Cash Advance – Indonesia", {"type": "cash_advance", "subsidiary": indo, "settlement": "exclude"},
         [_s(SUP), _s(PERSON, user="country_manager", min_amount=Decimal("30000000")), _s(GROUP, group="Treasury")],
         "Indonesia: supervisor; the country manager above IDR 30,000,000; then Treasury."),
        (30, "Cash Advance – large (USD 2,000+)", {"type": "cash_advance", "subsidiary": parent,
                                                   "settlement": "exclude", "min": Decimal("2000")},
         [_s(SUP), _s(PERSON, user="cfo"), _s(GROUP, group="Treasury")],
         "Large advances need the CFO before Treasury pays out."),
        (40, "Cash Advance – Sales", {"type": "cash_advance", "department": "Sales", "settlement": "exclude"},
         [_s(SUP), _s(GROUP, group="Sales Leadership"), _s(GROUP, group="Treasury")], ""),
        (41, "Cash Advance – Engineering", {"type": "cash_advance", "department": "Engineering",
                                           "settlement": "exclude"},
         [_s(SUP), _s(GROUP, group="Engineering Leads"), _s(GROUP, group="Treasury")], ""),
        (42, "Cash Advance – Finance", {"type": "cash_advance", "department": "Finance", "settlement": "exclude"},
         [_s(PERSON, user="cfo"), _s(GROUP, group="Treasury")],
         "Finance staff: the CFO approves (if the CFO asks, their supervisor approves instead)."),
        # --- Reimbursement -----------------------------------------------------------
        (100, "Reimbursement – Indonesia, large", {"type": "reimbursement", "subsidiary": indo,
                                                    "min": Decimal("15000000")},
         [_s(SUP), _s(PERSON, user="country_manager"), _s(GROUP, group="Finance Controllers")], ""),
        (110, "Reimbursement – Indonesia", {"type": "reimbursement", "subsidiary": indo},
         [_s(SUP)], "Indonesia, up to IDR 15,000,000: the supervisor only."),
        (120, "Sales reimbursements over 500", {"type": "reimbursement", "department": "Sales",
                                                "min": Decimal("500.01")},
         [_s(SUP), _s(GROUP, group="Finance Controllers")], "Supervisor, then one of the Finance Controllers."),
        (130, "Reimbursement – Sales", {"type": "reimbursement", "department": "Sales"},
         [_s(SUP), _s(PERSON, user="sales_director", min_amount=Decimal("200"))],
         "Supervisor; the Sales Director as well above 200."),
        (140, "Reimbursement – Engineering", {"type": "reimbursement", "department": "Engineering"},
         [_s(SUP), _s(GROUP, group="Engineering Leads", min_amount=Decimal("1000"))],
         "Supervisor; an Engineering Lead as well above 1,000."),
        (150, "Reimbursement – Finance", {"type": "reimbursement", "department": "Finance"},
         [_s(PERSON, user="cfo"), _s(FIN, min_amount=Decimal("1000"))],
         "The CFO; above 1,000 also a second Finance approval."),
        # --- Petty Cash --------------------------------------------------------------
        (200, "Petty Cash – Indonesia", {"type": "petty_cash", "subsidiary": indo},
         [_s(GROUP, group="Finance Controllers")], ""),
        (210, "Petty Cash – small (up to 100)", {"type": "petty_cash", "max": Decimal("100")},
         [_s(SUP)], "Small petty cash: the supervisor only, any department."),
        (220, "Petty Cash – Sales", {"type": "petty_cash", "department": "Sales"},
         [_s(SUP), _s(GROUP, group="Finance Controllers")], ""),
        (230, "Petty Cash – Engineering", {"type": "petty_cash", "department": "Engineering"},
         [_s(GROUP, group="Engineering Leads"), _s(GROUP, group="Finance Controllers")], ""),
        (240, "Petty Cash – Finance", {"type": "petty_cash", "department": "Finance"},
         [_s(PERSON, user="cfo")], ""),
        # --- an inactive example -------------------------------------------------------
        (900, "Old travel policy (inactive)", {"type": "reimbursement", "is_active": False},
         [_s(PERSON, user="cfo")], "Kept for reference; inactive rules are ignored."),
    ]


DEMO_ALLOWANCES = [
    # kind, name, currency, rate, NetSuite category
    ("mileage", "Car", "USD", "0.58", "Mileage"),
    ("mileage", "Motorcycle", "USD", "0.25", "Mileage"),
    ("mileage", "Car (Indonesia)", "IDR", "3500", "Mileage"),
    ("per_diem", "Domestic", "USD", "45", "Meals"),
    ("per_diem", "International", "USD", "90", "Meals"),
    ("per_diem", "Jakarta", "IDR", "600000", "Meals"),
]

DOCUMENT_NUMBERING = [
    ("reimbursement", "RB/{subsidiary}/{yy}{mm}/", "", 4),
    ("petty_cash", "PC/{location}/{yyyy}/", "", 4),
    ("cash_advance", "CA/{subsidiary}/{yy}/", "", 4),
    ("settlement", "ST/{subsidiary}/{yy}/", "/{department}", 4),
]


def load(stdout=None):
    User = get_user_model()
    say = stdout.write if stdout else (lambda *_: None)

    for username, first, last, email in APPROVERS:
        demo_login(email, first, last)

    # An Engineering employee (portal-only demo record; the mock NetSuite has none).
    engineer = demo_login("engineer@example.com", "Eko", "Engineer")
    parent = Subsidiary.objects.get(name="Parent Company")
    Employee.objects.update_or_create(ns_id="9021", defaults={
        "name": "Eko Engineer", "entity_id": "Eko Engineer", "email": "engineer@example.com", "user": engineer,
        "subsidiary": parent, "department": Department.objects.get(name="Engineering"),
        "ns_class": NsClass.objects.get(name="Services"), "location": Location.objects.get(name="Headquarters"),
        "supervisor": Employee.objects.get(ns_id="10")})          # Alex Manager

    # The Finance approval group: Finance steps and the fallback when no approver is available.
    finance = ApprovalGroup.finance() or ApprovalGroup.objects.create(name="Finance", is_finance=True)
    finance.members.add(*User.objects.filter(email="finance@example.com"))

    groups = {}
    for name, (description, members) in GROUPS.items():
        group, _ = ApprovalGroup.objects.update_or_create(name=name, defaults={"description": description})
        group.members.set(User.objects.filter(email__in=[EMAILS.get(m, m) for m in members]))
        groups[name] = group

    types = {t.kind: t for t in ExpenseTransactionType.objects.all()}
    for priority, name, cond, steps, description in rule_definitions():
        rule, _ = ApprovalRule.objects.update_or_create(name=name, defaults={
            "priority": priority, "description": description, "is_active": cond.get("is_active", True),
            "transaction_type": types[cond["type"]] if cond.get("type") else None,
            "subsidiary": Subsidiary.objects.get(name=cond["subsidiary"]) if cond.get("subsidiary") else None,
            "department": Department.objects.get(name=cond["department"]) if cond.get("department") else None,
            "settlement": cond.get("settlement", ApprovalRule.Settlement.ANY),
            "min_amount": cond.get("min"), "max_amount": cond.get("max"),
        })
        rule.steps.all().delete()
        for n, step in enumerate(steps, start=1):
            ApprovalRuleStep.objects.create(
                rule=rule, sequence=n, approver_type=step["approver_type"],
                user=User.objects.get(email=EMAILS.get(step["user"], step["user"])) if step.get("user") else None,
                group=groups[step["group"]] if step.get("group") else None,
                min_amount=step.get("min_amount"))
    say(f"  approval rules: {len(rule_definitions())} (+ default), groups: {len(GROUPS)}, "
        f"approvers: {', '.join(u for u, *_ in APPROVERS)}, engineer")

    # Date and amount formats: Indonesia shows 31/12/2026 and 1.234,56 (Setup → Company → Regional formats)
    Subsidiary.objects.filter(name="Indonesia Operations", date_format="", number_format="").update(
        date_format="d/m/Y", number_format="1.234,56")

    # Document numbering. Subsidiary and location prefixes come from NetSuite (mock); department
    # and class prefixes are portal-only, set here.
    for model, prefixes in ((Department, {"Sales": "SLS", "Engineering": "ENG", "Finance": "FIN",
                                          "Sales East": "SLE", "Sales West": "SLW"}),
                            (NsClass, {"Product A": "PRA", "Services": "SVC"})):
        for name, prefix in prefixes.items():
            model.objects.filter(name=name, doc_number_prefix="").update(doc_number_prefix=prefix)
    from .models import AllowanceRate, Currency, ExpenseCategory
    cats = {c.name: c for c in ExpenseCategory.objects.all()}
    curs = {c.symbol: c for c in Currency.objects.all()}
    for kind, name, symbol, rate, category in DEMO_ALLOWANCES:
        AllowanceRate.objects.get_or_create(kind=kind, name=name, defaults={
            "currency": curs[symbol], "rate": Decimal(rate), "category": cats[category]})
    from .models import AdvancePolicy
    policy = AdvancePolicy.current()
    if not policy.is_active:
        policy.max_open, policy.settle_within_days, policy.blocking = 3, 30, True
        policy.max_outstanding = {"USD": "3000", "IDR": "45000000"}
        policy.reminder_days = "30, 60, 90"
        policy.save()
    DocumentNumbering.ensure_all()
    for doc_type, prefix, suffix, digits in DOCUMENT_NUMBERING:
        DocumentNumbering.objects.filter(document_type=doc_type, enabled=False).update(
            enabled=True, prefix=prefix, suffix=suffix, min_digits=digits)
    say("  document numbering: " + ", ".join(p + "…" + s for _, p, s, _ in DOCUMENT_NUMBERING))



# --- budgets, corporate cards, recurring reports --------------------------------------------------------
DEMO_BUDGETS = [
    # name, period, amount, currency, subsidiary, department, category, blocking
    ("Sales travel and meals", "month", "4000", "USD", None, "Sales", None, False),
    ("Engineering", "quarter", "15000", "USD", None, "Engineering", None, False),
    ("Meals – whole company", "month", "2500", "USD", None, None, "Meals", False),
    ("Indonesia operations", "year", "500000000", "IDR", "Indonesia Operations", None, None, True),
]
DEMO_CARDS = [("9101", "4401"), ("9002", "4402"), ("11", "4403")]       # employee ns_id, card last 4 digits
MERCHANTS = [("Grab", "18.40"), ("Starbucks", "9.75"), ("Hotel Mulia", "245.00"), ("Garuda Indonesia", "380.00"),
             ("Uber", "27.10"), ("Sushi Tei", "64.20"), ("Shell", "41.00"), ("Blue Bird Taxi", "12.30")]


def load_extras(stdout=None):
    """Budgets, corporate cards with charges (some on a report), a recurring report and a cost-center limit."""
    from datetime import timedelta

    from django.utils import timezone

    from . import cards, recurring
    from .models import (
        Budget, CardTransaction, CategoryLimit, CorporateCard, Currency, ExpenseCategory, ExpenseReport,
        RecurringReport,
    )

    say = stdout.write if stdout else (lambda *_: None)
    today = timezone.localdate()
    curs = {c.symbol: c for c in Currency.objects.all()}
    cats = {c.name: c for c in ExpenseCategory.objects.all()}
    for name, period, amount, symbol, subsidiary, department, category, blocking in DEMO_BUDGETS:
        if symbol not in curs:
            continue
        Budget.objects.update_or_create(name=name, year=today.year, defaults={
            "period": period, "amount": Decimal(amount), "currency": curs[symbol], "blocking": blocking,
            "subsidiary": Subsidiary.objects.filter(name=subsidiary).first() if subsidiary else None,
            "department": Department.objects.filter(name=department).first() if department else None,
            "category": cats.get(category) if category else None})

    count = 0
    for ns_id, last4 in DEMO_CARDS:
        employee = Employee.objects.filter(ns_id=ns_id).first()
        if employee is None:
            continue
        card, _ = CorporateCard.objects.get_or_create(last4=last4, defaults={"employee": employee,
                                                                             "name": "Company Visa"})
        for n, (merchant, amount) in enumerate(MERCHANTS):
            _, created = CardTransaction.objects.get_or_create(reference=f"DEMO-{last4}-{n}", defaults={
                "card": card, "employee": card.employee, "transaction_date": today - timedelta(days=3 + 5 * n),
                "merchant": merchant, "amount": Decimal(amount), "currency": card.employee.currency or curs["USD"]})
            count += created
        CardTransaction.objects.get_or_create(reference=f"DEMO-{last4}-refund", defaults={
            "card": card, "employee": card.employee, "transaction_date": today - timedelta(days=9),
            "merchant": "Refund – Hotel Mulia", "amount": Decimal("-45.00"),
            "currency": card.employee.currency or curs["USD"], "excluded": True})
    for n in range(2):        # a card nobody has registered yet
        CardTransaction.objects.get_or_create(reference=f"DEMO-9999-{n}", defaults={
            "transaction_date": today - timedelta(days=4 + n), "merchant": "AirAsia", "amount": Decimal("120.00"),
            "currency": curs["USD"]})
    sam = Employee.objects.filter(ns_id="11").first()
    if sam and sam.user and not CardTransaction.objects.filter(employee=sam).exclude(line=None).exists():
        first_two = list(CardTransaction.objects.filter(employee=sam, line=None, excluded=False)
                         .order_by("transaction_date")[:2])
        if first_two:
            cards.add_to_report(sam.user, first_two, cats.get("Ground Transport") or cats["Meals"],
                                purpose="Corporate card – client visits (demo)")
    if sam and not RecurringReport.objects.filter(employee=sam).exists():
        template = ExpenseReport(employee=sam, purpose="Mobile phone plan (demo)", tran_date=today.replace(day=5))
        RecurringReport.objects.create(
            employee=sam, created_by=sam.user, purpose=template.purpose, day_of_month=5,
            lines=[{"category": cats["Ground Transport"].pk if "Ground Transport" in cats else cats["Meals"].pk,
                    "memo": "Phone plan", "amount": "45.00", "currency": curs["USD"].pk, "custom_values": {}}],
            next_date=recurring.next_occurrence(5, today))
    if "Meals" in cats and not CategoryLimit.objects.filter(custom_conditions__has_key="cost_center").exists():
        CategoryLimit.objects.create(category=cats["Meals"], currency=curs["USD"], max_amount=Decimal("250"),
                                     custom_conditions={"cost_center": ["1"]})
    say(f"  budgets: {len(DEMO_BUDGETS)}, corporate cards: {len(DEMO_CARDS)} ({count} new charges), "
        "a recurring report, a cost-center limit")
