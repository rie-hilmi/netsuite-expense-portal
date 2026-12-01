"""
Sample transactions for the demo account: 25 employees, and for each employee record at least
10 Reimbursements, 10 Petty Cash reports and 10 Cash Advances (plus their settlements), going
through the real workflow (services.submit / approve / reject / create_settlement / NetSuite
status), so approval chains, history, numbers and policy warnings are genuine.

Scenarios cycle per employee so that, across the account, every state and variation appears:

* Reimbursement and Petty Cash: draft; draft that cannot be submitted (missing receipt, over a
  blocking limit, future date, closed period); returned by the approver; pending at the first
  step; pending at a later step; approved and posted; posting failed; paid; a NetSuite event
  (deleted in NetSuite, payment reversed, waiting to be posted); and a special case (entered by an
  expense delegate, approved by an out-of-office delegate, foreign currency with a rate warning,
  possible duplicate).
* Cash Advance: draft; returned; pending; approved but not paid; paid and open in every aging
  bucket; settlement draft; settlement pending; settled with money returned; settled with extra
  money due; settled with nothing spent.

Not sent through the workflow: e-mails (switched off while generating) and NetSuite postings
(numbers EXP5xxxx are set directly; the simulated NetSuite is not called).
"""
import io
import random
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from .demo import demo_login
from .models import (
    ApprovalDelegation, Currency, Department, Employee, ExpenseCategory, ExpenseReport, ExpenseTransactionType,
    Location, NsClass, Subsidiary,
)

MARK = "[Demo]"
# ns_id, first, last, login e-mail (None: no portal login), subsidiary ns_id, department, class, location,
# supervisor ns_id
EMPLOYEES = [
    ("9001", "Carla", "Wijaya", "cfo@example.com", "1", "Finance", "Services", "Headquarters", None),
    ("9002", "Dewi", "Santoso", "sales.director@example.com", "1", "Sales", "Product A", "Headquarters", "10"),
    ("9003", "Eka", "Pratama", "eng.lead@example.com", "1", "Engineering", "Services", "Headquarters", "10"),
    ("9004", "Tara", "Halim", "treasury@example.com", "1", "Finance", "Services", "Headquarters", "9001"),
    ("9005", "Budi", "Hartono", "country.manager@example.com", "2", "Sales", "Services", "Jakarta Office", "10"),
    ("9101", "Andi", "Wijaya", "andi@example.com", "1", "Sales East", "Product A", "Headquarters", "9002"),
    ("9102", "Putri", "Lestari", "putri@example.com", "1", "Sales East", "Product A", "Headquarters", "9101"),
    ("9103", "Bayu", "Saputra", "bayu@example.com", "1", "Sales West", "Product A", "Headquarters", "9002"),
    ("9104", "Citra", "Dewanti", "citra@example.com", "1", "Sales West", "Services", "Headquarters", "9103"),
    ("9105", "Fajar", "Nugroho", "fajar@example.com", "1", "Engineering", "Services", "Headquarters", "9003"),
    ("9106", "Gita", "Permata", "gita@example.com", "1", "Engineering", "Product A", "Headquarters", "9003"),
    ("9107", "Hendra", "Kusuma", "hendra@example.com", "1", "Engineering", "Services", "Headquarters", "9105"),
    ("9108", "Indah", "Sari", "indah@example.com", "1", "Finance", "Services", "Headquarters", "9001"),
    ("9109", "Joko", "Susilo", "joko@example.com", "1", "Finance", "Product A", "Headquarters", "9001"),
    ("9110", "Kartika", "Ayu", "kartika@example.com", "2", "Sales", "Services", "Jakarta Office", "9005"),
    ("9111", "Lukman", "Hakim", "lukman@example.com", "2", "Engineering", "Services", "Jakarta Warehouse", "9005"),
    ("9112", "Maya", "Anggraini", "maya@example.com", "2", "Finance", "Services", "Jakarta Office", "9005"),
    ("9113", "Nanda", "Pratiwi", "nanda@example.com", "2", "Sales", "Product A", "Jakarta Warehouse", "9110"),
    ("9114", "Oscar", "Pranata", None, "1", "Engineering", "Services", "Headquarters", "9003"),
    ("9115", "Rudi", "Hartanto", "rudi@example.com", "1", "Engineering", "Product A", "Headquarters", "9114"),
]
# expense delegates: employee ns_id -> delegate login (Fiona already enters for Alex)
DELEGATES = {"9101": "putri@example.com", "9114": "gita@example.com", "9001": "indah@example.com"}

REIMBURSEMENT_FLOW = ["draft", "draft_problem", "returned", "pending", "pending_later", "approved_sent",
                      "approved_failed", "paid", "netsuite_event", "special"]
ADVANCE_FLOW = ["draft", "returned", "pending", "approved_unpaid", "open", "open_older", "settle_draft",
                "settle_pending", "settle_returned", "settle_extra"]
AGING_DAYS = [(8, 95), (40, 20), (75, 50), (110, 12)]          # (open, open_older) days since payment
PROBLEMS = ["missing_receipt", "blocking_limit", "future_date", "closed_period"]
EVENTS = ["deleted_in_netsuite", "payment_reversed", "waiting_to_post"]
CENTERS = {"Sales East": "2", "Sales West": "3"}


def ensure_employees():
    """The demo's NetSuite-style employee records (portal-only, like Eko Engineer) and their logins."""
    User = get_user_model()
    subs = {s.ns_id: s for s in Subsidiary.objects.all()}
    for ns_id, first, last, email, sub, dept, cls, loc, _ in EMPLOYEES:
        user = None
        if email:
            user = User.objects.filter(email=email).first() or demo_login(email, first, last)
            demo_login(email)                                    # member of this account
        Employee.objects.update_or_create(ns_id=ns_id, defaults={
            "name": f"{first} {last}", "entity_id": f"{first} {last}", "email": email or "", "user": user,
            "subsidiary": subs[sub], "department": Department.objects.get(name=dept),
            "ns_class": NsClass.objects.get(name=cls), "location": Location.objects.get(name=loc),
            "is_active": True})
    for ns_id, *_rest, supervisor in EMPLOYEES:
        if supervisor:
            Employee.objects.filter(ns_id=ns_id).update(supervisor=Employee.objects.get(ns_id=supervisor))
    for ns_id, email in DELEGATES.items():
        Employee.objects.get(ns_id=ns_id).expense_delegates.add(User.objects.get(email=email))


class Generator:
    def __init__(self):
        from .org import _request_scope

        self.today = timezone.localdate()
        self.now = timezone.now()
        self.kinds = {t.kind: t for t in ExpenseTransactionType.objects.all()}
        self.cat = {c.name: c for c in ExpenseCategory.objects.all()}
        self.cur = {c.symbol: c for c in Currency.objects.all()}
        self.scope = _request_scope
        self.counts = {}
        self.receipt = self._file("receipts/demo/receipt.jpg")
        self.proof = self._file("returns/demo/transfer-proof.jpg")

    # --- helpers -----------------------------------------------------------------------
    def _file(self, name):
        if not default_storage.exists(name):
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (60, 80), (245, 245, 240)).save(buf, "JPEG")
            name = default_storage.save(name, ContentFile(buf.getvalue()))
        return name

    def fresh_chart(self):
        self.scope.get().clear()

    def note(self, scenario):
        self.counts[scenario] = self.counts.get(scenario, 0) + 1

    def scale(self, emp, amount):
        """Amounts are written in USD; Indonesian employees claim in IDR."""
        base = emp.subsidiary.currency
        return (Decimal(amount) * 15000).quantize(Decimal("1000")) if base and base.symbol == "IDR" \
            else Decimal(amount)

    def cap(self, emp, category, amount, currency):
        """Stay under the employee's blocking limit (a submitted report could not be over it)."""
        from .models import CategoryLimit

        caps = []
        for limit in CategoryLimit.objects.filter(category=self.cat[category], currency=currency, blocking=True) \
                .prefetch_related("departments", "classes", "locations"):
            if all(not getattr(limit, dims).exists() or getattr(limit, dims).filter(pk=getattr(emp, attr + "_id")).exists()
                   for dims, attr in (("departments", "department"), ("classes", "ns_class"),
                                      ("locations", "location"))):
                caps.append(limit.max_amount)
        return min(amount, (min(caps) * Decimal("0.9")).quantize(Decimal("1"))) if caps else amount

    def make(self, emp, kind, purpose, day, lines, *, receipts=True, entered_by=None, foreign=None,
             rate_override=None, line_day=None, over_limit=False, allowances=()):
        from .rates import lookup

        user = entered_by or emp.user
        from . import custom_fields as cf
        from .models import CustomField

        center = CENTERS.get(emp.department.name if emp.department else "", "1")
        field = self._fields.get("cost_center") if hasattr(self, "_fields") else None
        if field is None:
            self._fields = {f.key: f for f in CustomField.objects.prefetch_related("options")}
            field = self._fields.get("cost_center")
        custom = {"cost_center": cf.to_storage(field, center) if field else center}   # stored like the form does
        if "Customer" in purpose or "Client" in purpose:
            custom["project_code"] = "PRJ-104"
        r = ExpenseReport(employee=emp, purpose=f"{MARK} {purpose}", tran_date=day,
                          transaction_type=self.kinds[kind], entered_by=user, custom_values=custom)
        r.apply_employee_segments()
        r.save()
        base = emp.subsidiary.currency
        for n, (category, amount) in enumerate(lines):
            currency, rate = base, Decimal("1")
            if foreign and n == 0:
                currency = self.cur[foreign]
                rate = rate_override or lookup(currency, base, day).rate or Decimal("1")
                amount = Decimal(amount)
            else:
                amount = self.scale(emp, amount)
                if not over_limit:
                    amount = self.cap(emp, category, amount, currency)
            line_custom = {}
            if kind == "reimbursement" and category == "Meals":
                line_custom["attendees"] = "3"
            if emp.department and emp.department.name.startswith("Sales"):
                line_custom["customer_ref"] = f"CUST-{100 + n}"
            line = r.lines.create(expense_date=line_day or day, category=self.cat[category], amount=amount,
                                  currency=currency,
                                  exchange_rate=rate, memo=f"{category} – {purpose}"[:255],
                                  custom_values=line_custom)
            if receipts and kind != "cash_advance":
                line.receipt.name = self.receipt
                line.save(update_fields=["receipt"])
        for allowance_kind, quantity in allowances:   # mileage / per diem: amount = quantity × rate, no receipt
            from .models import AllowanceRate

            rate = AllowanceRate.objects.filter(kind=allowance_kind, currency=base, is_active=True).order_by("pk").first()
            if rate:
                r.lines.create(expense_date=line_day or day, allowance_rate=rate, quantity=Decimal(quantity),
                               category=rate.category, currency=rate.currency, amount=rate.amount_for(quantity),
                               exchange_rate=Decimal("1"),
                               memo=("Drive to the client site" if allowance_kind == "mileage" else "Daily allowance"))
        return r

    def comment(self, r, user, text):
        from . import services

        if user is not None:
            services.add_comment(r, user, text)

    def submit(self, r):
        from . import services

        services.submit(r, r.entered_by)
        r.refresh_from_db()

    def approvers(self, r, delegated=False):
        from . import services

        users = services.approval_recipients(r)
        if delegated:
            users = [u for u in users if services.approval_role(u, r).startswith("Delegated")] or users
        return [u for u in users if services.can_approve(u, r)]

    def approve_step(self, r, delegated=False):
        from . import services

        who = self.approvers(r, delegated)
        services.approve(r, who[0])
        r.refresh_from_db()

    def approve_all(self, r, delegated=False):
        while r.status == ExpenseReport.Status.PENDING_APPROVAL:
            self.approve_step(r, delegated)

    def returned(self, r, reason):
        from . import services

        services.reject(r, self.approvers(r)[0], reason)
        r.refresh_from_db()

    def post(self, r):
        ExpenseReport.objects.filter(pk=r.pk).update(
            sync_status=ExpenseReport.SyncStatus.SENT, ns_internal_id=str(50000 + r.pk),
            ns_tran_id=f"EXP{50000 + r.pk}", synced_at=self.now, sync_attempts=1)
        r.refresh_from_db()

    def pay(self, r, paid):
        from . import services

        services.apply_netsuite_status(r, "paid", paid_date=min(paid, self.today),
                                       payment_reference=f"BP-{r.pk:05d}", ns_status="Paid In Full")
        r.refresh_from_db()

    def dates(self, r, day):
        """Make the workflow timestamps fit the report date (the workflow ran 'now')."""
        submitted = timezone.make_aware(datetime.combine(day + timedelta(days=1), time(9, 0)))
        if submitted > self.now:
            submitted = self.now - timedelta(hours=2)
        fields = {}
        if r.submitted_at:
            fields["submitted_at"] = submitted
        if r.approved_at:
            fields["approved_at"] = min(submitted + timedelta(days=2), self.now)
        if fields:
            ExpenseReport.objects.filter(pk=r.pk).update(**fields)
            r.approval_steps.exclude(acted_at=None).update(acted_at=fields.get("approved_at", submitted))

    # --- Reimbursement and Petty Cash ------------------------------------------------------
    def expense(self, emp, idx, kind, n, scenario, delegate):
        small = kind == "petty_cash"
        rnd = random.Random(f"{emp.ns_id}-{kind}-{n}")
        if small:
            lines = [("Ground Transport", rnd.choice(["18", "35", "60", "85", "120", "240"])),
                     ("Meals", rnd.choice(["12", "25", "48"]))][: 1 + n % 2]
        else:
            amount = ["45", "160", "320", "540", "1250"][(idx + n) % 5]
            lines = [("Meals", rnd.choice(["38", "64", "95"])), ("Ground Transport", "22.50"),
                     ("Airfare", amount), ("Lodging", rnd.choice(["150", "210", "380"]))][: 1 + (idx + n) % 4]
        label = "Petty cash" if small else "Trip"
        day = self.today - timedelta(days=[3, 6, 9, 14, 18, 25, 33, 45, 60, 80][n])
        kw = {}
        if scenario == "draft":
            r = self.make(emp, kind, f"{label}: preparing", self.today - timedelta(days=1), lines, **kw)
        elif scenario == "draft_problem":
            problem = PROBLEMS[idx % len(PROBLEMS)]
            if problem == "missing_receipt":
                r = self.make(emp, kind, f"{label}: receipt still missing", day, lines, receipts=False)
            elif problem == "blocking_limit":
                r = self.make(emp, kind, f"{label}: hotel over the limit", day, [("Lodging", "450")],
                              over_limit=True)
            elif problem == "future_date":
                r = self.make(emp, kind, f"{label}: dated next week", self.today + timedelta(days=7), lines)
            else:
                closed = date(2026, 10, 15)          # Oct 2026 is A/P locked in the simulated NetSuite
                r = self.make(emp, kind, f"{label}: in a closed period", closed, lines)
            scenario = f"draft_problem:{problem}"
        else:
            entered = delegate if scenario == "special" and delegate and idx % 2 == 0 else None
            foreign = "EUR" if scenario == "special" and not entered and emp.subsidiary.currency.symbol == "USD" \
                else ("USD" if scenario == "special" and not entered else None)
            purpose = {"returned": f"{label}: returned for a missing detail", "pending": f"{label}: client meeting",
                       "pending_later": f"{label}: Customer workshop", "approved_sent": f"{label}: team offsite",
                       "approved_failed": f"{label}: conference", "paid": f"{label}: Client visit",
                       "netsuite_event": f"{label}: branch visit", "special": f"{label}: Customer dinner abroad"}[scenario]
            if scenario == "special" and foreign:
                lines = [("Meals", "120" if foreign == "EUR" else "80")] + lines[:1]
            allowances = ()
            if kind == "reimbursement" and scenario in ("pending", "approved_sent", "paid"):
                allowances = [("mileage", str(25 + 15 * ((idx + n) % 6)))]
            elif kind == "reimbursement" and scenario in ("pending_later", "special"):
                allowances = [("per_diem", str(1 + (idx + n) % 4))]
            r = self.make(emp, kind, purpose, day, lines, entered_by=entered, foreign=foreign,
                          rate_override=Decimal("1.25") if foreign == "EUR" and idx % 3 == 0 else None,
                          allowances=allowances)
            if scenario == "special":
                scenario = "special:" + ("entered_by_delegate" if entered else
                                         "rate_warning" if foreign == "EUR" and idx % 3 == 0 else "foreign_currency")
            self.submit(r)
            if scenario == "returned":
                self.comment(r, self.approvers(r)[0], "Who attended the dinner? I need the names for this one.")
                self.returned(r, "Please add the attendee names in the memo.")
                self.comment(r, r.entered_by, "Sorry, I will add them and send it again today.")
            elif scenario == "pending":
                if n % 2 == 0:
                    self.comment(r, r.entered_by, "The second taxi was shared with a colleague, so it is half.")
                    self.comment(r, self.approvers(r)[0], "Noted, thanks. I will look at it this week.")
            elif scenario == "pending_later":
                if len(r.approval_steps.filter(status="pending")) > 1:
                    self.approve_step(r)
                else:
                    scenario = "pending"            # this employee's chain has one step only
            else:
                delegated = scenario.startswith("special") and idx % 2 == 1
                if delegated:
                    self.out_of_office(r)
                self.approve_all(r, delegated=delegated)
                if delegated:
                    scenario += "+approved_by_out_of_office_delegate"
                    self.end_out_of_office()
                if scenario == "approved_failed":
                    ExpenseReport.objects.filter(pk=r.pk).update(
                        sync_status=ExpenseReport.SyncStatus.FAILED, sync_attempts=3,
                        last_sync_error="Token request failed (401): invalid_client")
                elif scenario == "netsuite_event":
                    event = EVENTS[idx % len(EVENTS)]
                    scenario = f"netsuite_event:{event}"
                    if event != "waiting_to_post":
                        self.post(r)
                    if event == "deleted_in_netsuite":
                        from . import services
                        services.mark_deleted_in_netsuite(r, ns_internal_id=r.ns_internal_id, deleted_by="AP Clerk")
                    elif event == "payment_reversed":
                        from . import services
                        self.pay(r, day + timedelta(days=10))
                        services.apply_netsuite_status(r, "approved", ns_status="Payment voided")
                else:
                    self.post(r)
                    if scenario in ("paid",) or scenario.startswith("special"):
                        self.pay(r, day + timedelta(days=rnd.randint(5, 12)))
            r.refresh_from_db()
            self.dates(r, day)
        self.note(f"{kind}:{scenario}")
        return r

    # --- Cash Advance ---------------------------------------------------------------------------
    def advance(self, emp, idx, n, scenario):
        lines = [("Airfare", ["300", "450", "600", "900", "2400"][(idx + n) % 5]),
                 ("Lodging", ["200", "350", "500"][(idx + n) % 3])]
        open_days, older_days = AGING_DAYS[(idx + n) % len(AGING_DAYS)]
        label = ["Roadshow", "Vendor audit", "Branch opening", "Training", "Trade fair"][(idx + n) % 5]
        if scenario == "draft":   # dated today; the trip itself is planned (future line dates are fine)
            r = self.make(emp, "cash_advance", f"Advance: {label} (planning)", self.today, lines,
                          line_day=self.today + timedelta(days=14))
            self.note(f"cash_advance:{scenario}")
            return r
        paid_days = {"open": open_days, "open_older": older_days}.get(scenario, 20 + 5 * n)
        planned = scenario in ("returned", "pending")
        day = self.today - timedelta(days=1) if planned else self.today - timedelta(days=paid_days + 4)
        r = self.make(emp, "cash_advance", f"Advance: {label}", day, lines,
                      line_day=self.today + timedelta(days=10) if planned else day + timedelta(days=2))
        self.submit(r)
        if scenario == "returned":
            self.returned(r, "Split the hotel and the flight into separate advances.")
        elif scenario != "pending":
            self.approve_all(r)
            self.post(r)
            if scenario != "approved_unpaid":
                self.pay(r, self.today - timedelta(days=paid_days))
        self.dates(r, day if day <= self.today else self.today - timedelta(days=1))
        if scenario.startswith("settle_"):
            scenario = self.settle(emp, idx, r, scenario)
        elif scenario.startswith("open"):
            scenario = f"{scenario}:{paid_days}_days"
        self.note(f"cash_advance:{scenario}")
        return r

    def settle(self, emp, idx, advance, scenario):
        from . import services

        st = services.create_settlement(advance, advance.entered_by)
        zero = scenario == "settle_extra" and idx % 2 == 1
        for line in st.lines.all():
            factor = Decimal("0") if zero else {"settle_draft": Decimal("0.9"), "settle_pending": Decimal("0.8"),
                                                 "settle_returned": Decimal("0.7"), "settle_extra": Decimal("1.2")}[scenario]
            line.amount = self.cap(emp, line.category.name, (line.amount * factor).quantize(Decimal("0.01")),
                                   line.currency)
            line.receipt.name = self.receipt if line.amount else ""
            line.save(update_fields=["amount", "receipt"])
        st.refresh_from_db()
        if scenario == "settle_returned":
            st.return_payment_date = self.today - timedelta(days=2)
            st.return_proof.name = self.proof
            st.save(update_fields=["return_payment_date", "return_proof"])
        if scenario == "settle_draft":
            return "settlement_draft"
        self.submit(st)
        if scenario == "settle_pending":
            return "settlement_pending (money to return)"
        self.approve_all(st)
        if zero:
            ExpenseReport.objects.filter(pk=st.pk).update(sync_status=ExpenseReport.SyncStatus.NOT_NEEDED)
            return "settled: nothing spent (nothing posted)"
        self.post(st)
        if scenario == "settle_extra":
            self.pay(st, self.today - timedelta(days=1))
            return "settled: extra money due (paid)"
        return "settled: money returned"

    # --- out-of-office approvals ------------------------------------------------------------
    def out_of_office(self, r):
        """Let the current approver's subordinate (or another person) approve for them today."""
        who = self.approvers(r)
        if not who:
            return
        approver = who[0]
        User = get_user_model()
        stand_in = User.objects.filter(email="hendra@example.com").exclude(pk=approver.pk).first() \
            or User.objects.filter(email="joko@example.com").first()
        self._ooo = ApprovalDelegation.objects.create(
            delegator=approver, delegate=stand_in, start_date=self.today, end_date=self.today,
            reason="Annual leave (demo)")
        self.fresh_chart()

    def end_out_of_office(self):
        ooo = getattr(self, "_ooo", None)
        if ooo:   # keep it as history: a delegation that ended last month
            ApprovalDelegation.objects.filter(pk=ooo.pk).update(start_date=self.today - timedelta(days=40),
                                                                end_date=self.today - timedelta(days=33))
            self._ooo = None
            self.fresh_chart()

    # --- all -----------------------------------------------------------------------------------
    def run(self, employees):
        delegates = {e.pk: e.expense_delegates.first() for e in employees}
        for idx, emp in enumerate(employees):
            delegate = delegates.get(emp.pk)
            for kind in ("reimbursement", "petty_cash"):
                for n, scenario in enumerate(REIMBURSEMENT_FLOW):
                    self.expense(emp, idx, kind, n, scenario, delegate)
            for n, scenario in enumerate(ADVANCE_FLOW):
                self.advance(emp, idx, n, scenario)


def generate(stdout=None, limit=None):
    """Create the sample transactions once (skipped when the account already has [Demo] reports)."""
    from . import services  # noqa: F401  (patched below)
    from .org import _request_scope
    from .policy import PolicyResult

    if ExpenseReport.objects.filter(purpose__startswith=MARK).exists():
        return
    ensure_employees()
    employees = list(Employee.objects.exclude(user=None, expense_delegates=None)
                     .select_related("subsidiary__currency", "department", "user").order_by("ns_id"))
    if limit:
        employees = employees[:limit]
    token = _request_scope.set({})
    try:
        with ExitStack() as stack:
            stack.enter_context(mock.patch("expenses.services.notify"))          # no e-mails for samples
            stack.enter_context(mock.patch("expenses.tasks.enqueue"))            # no NetSuite postings
            stack.enter_context(mock.patch("expenses.policy.check", lambda report: PolicyResult()))
            gen = Generator()
            original_make = gen.make

            def make(emp, *a, entered_by=None, **kw):   # employees without a login: their delegate enters
                if entered_by is None and emp.user is None:
                    entered_by = emp.expense_delegates.first()
                return original_make(emp, *a, entered_by=entered_by, **kw)
            gen.make = make
            gen.run(employees)
    finally:
        _request_scope.reset(token)
    if stdout:
        total = ExpenseReport.objects.filter(purpose__startswith=MARK).count()
        stdout.write(f"  sample transactions: {total} reports for {len(employees)} employee records "
                     f"({len(gen.counts)} scenarios)")
    return gen.counts
