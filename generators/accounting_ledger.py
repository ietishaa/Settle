"""Synthetic accounting system: chart of accounts, vendors, AP and the general ledger.

Every journal entry passes through :meth:`Ledger.post_je`, which refuses any
entry whose debits and credits differ, so the GL balances by construction,
including the deliberately wrong entries.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from generators import config as C
from generators.bank_feed import OPERATING, BankFeed
from generators.common import Context, add_business_days, cents, is_business_day, month_end, period, utc_ts

SYSTEM = "accounting_ledger"

SYSTEM_HOURS = (22, 24)  # nightly integration jobs, ~6-8pm US Eastern
CLOSE_USERS = ("mchen", "aokafor", "jlindqvist")
UNUSUAL_USERS = ("temp_admin", "it_support", "rpike")


@dataclass(frozen=True)
class Line:
    account_id: str
    debit: int = 0
    credit: int = 0
    case_id: str | None = None
    tort_id: str | None = None
    vendor_id: str | None = None
    memo: str | None = None


def dr(account: str, amount: int, **dims: str | None) -> Line:
    return Line(account, debit=amount, **dims)


def cr(account: str, amount: int, **dims: str | None) -> Line:
    return Line(account, credit=amount, **dims)


@dataclass
class OpenInvoice:
    invoice_id: str
    vendor_id: str
    amount: int
    due: date
    available: date  # date the invoice exists in AP (later for late arrivals)


class UnbalancedEntryError(ValueError):
    pass


class Ledger:
    def __init__(self, ctx: Context, bank: BankFeed) -> None:
        self.ctx = ctx
        self.bank = bank
        self.open_invoices: dict[str, OpenInvoice] = {}
        self.prepaid = cents(C.OPENING["prepaid"])
        self._interest_accruals: dict[date, int] = {}

    # ------------------------------------------------------------------ core
    def post_je(
        self,
        entry_date: date,
        source: str,
        description: str,
        lines: list[Line],
        *,
        created_by: str,
        reference_id: str | None = None,
        landing: date | None = None,
        hours: tuple[int, int] = SYSTEM_HOURS,
    ) -> str:
        """Validate and emit one balanced journal entry; returns its journal_id."""
        lines = [ln for ln in lines if ln.debit or ln.credit]
        if len(lines) < 2:
            raise UnbalancedEntryError(f"{description}: needs at least two non-zero lines")
        for ln in lines:
            if (ln.debit < 0 or ln.credit < 0) or (ln.debit and ln.credit):
                raise UnbalancedEntryError(f"{description}: bad line {ln}")
            if ln.account_id not in C.ACCOUNT_IDS:
                raise UnbalancedEntryError(f"{description}: unknown account {ln.account_id}")
        debits, credits = sum(ln.debit for ln in lines), sum(ln.credit for ln in lines)
        if debits != credits:
            raise UnbalancedEntryError(f"{description}: debits {debits} != credits {credits}")

        ctx = self.ctx
        landing = landing or ctx.today
        jid = ctx.next_id("JE", 8)
        ctx.emit(SYSTEM, "gl_journal_entries", {
            "journal_id": jid, "entry_date": entry_date, "period": period(entry_date),
            "posted_at": utc_ts(landing, ctx.rng, hours), "source": source,
            "reference_id": reference_id, "description": description, "created_by": created_by,
        }, landing)
        for n, ln in enumerate(lines, start=1):
            ctx.emit(SYSTEM, "gl_journal_lines", {
                "journal_id": jid, "line_no": n, "account_id": ln.account_id,
                "debit": ln.debit, "credit": ln.credit, "case_id": ln.case_id,
                "tort_id": ln.tort_id, "vendor_id": ln.vendor_id, "memo": ln.memo,
            }, landing)
        return jid

    # ------------------------------------------------------------------ day one
    def open(self, opening_case_costs: list[tuple[str, str, int]]) -> None:
        """Emit reference data and the opening balance entry."""
        ctx = self.ctx
        for acct, name, typ, normal in C.CHART_OF_ACCOUNTS:
            ctx.emit(SYSTEM, "chart_of_accounts", {
                "account_id": acct, "account_name": name, "account_type": typ, "normal_balance": normal,
            })
        for vid, name, cat, method, terms, acct in C.VENDORS:
            ctx.emit(SYSTEM, "vendors", {
                "vendor_id": vid, "vendor_name": name, "category": cat, "payment_method": method,
                "payment_terms_days": terms, "default_account_id": acct,
            })
        o = {k: cents(v) for k, v in C.OPENING.items()}
        lines = [
            dr("1000", o["cash_operating"]),
            dr("1300", o["prepaid"]),
            dr("1500", o["fixed_assets"]),
            cr("1510", o["accum_depreciation"]),
            cr("2500", o["facility_balance"]),
        ]
        lines += [dr("1200", amt, case_id=cid, tort_id=tid, memo="Opening case cost balance")
                  for cid, tid, amt in opening_case_costs]
        plug = sum(ln.debit - ln.credit for ln in lines)
        lines.append(cr("3000", plug) if plug >= 0 else dr("3000", -plug))
        self.post_je(ctx.today, "OPENING", "Opening balances (system migration)", lines,
                     created_by="mchen", hours=(13, 22))

    # ------------------------------------------------------------------ AP
    def create_invoice(
        self,
        vendor_id: str,
        amount: int,
        description: str,
        *,
        case_id: str | None = None,
        tort_id: str | None = None,
        account_id: str | None = None,
    ) -> str:
        """Book a vendor bill (Dr expense/asset, Cr AP), injecting AP dirty data at configured rates."""
        ctx, rng = self.ctx, self.ctx.rng
        _, _, category, _, terms, default_acct = C.VENDOR_BY_ID[vendor_id]
        account = account_id or default_acct
        inv_id = ctx.next_id("INV", 8)
        anomalies: list[tuple[str, str]] = []

        if case_id and rng.random() < C.DIRTY["missing_case_id"]:
            anomalies.append(("missing_case_id", f"Case cost invoice for {case_id} entered without case_id"))
            case_id = None
        if rng.random() < C.DIRTY["miscoded_account"]:
            wrong = _miscode(account, rng)
            anomalies.append(("miscoded_account", f"Coded to {wrong}, should be {account}"))
            account = wrong
        landing = ctx.today
        if rng.random() < C.DIRTY["late_invoice"]:
            landing = ctx.today + timedelta(days=int(rng.integers(*C.LATE_DAYS)))
            anomalies.append(("late_arriving_record", f"Invoice dated {ctx.today} entered {landing}"))

        jid = self.post_je(
            ctx.today, "AP", f"{category.replace('_', ' ').title()}: {description}",
            [dr(account, amount, case_id=case_id, tort_id=tort_id, vendor_id=vendor_id),
             cr("2000", amount, vendor_id=vendor_id, case_id=case_id, tort_id=tort_id)],
            created_by="svc_ap_sync", reference_id=inv_id, landing=landing,
        )
        due = ctx.today + timedelta(days=terms)
        ctx.emit(SYSTEM, "ap_invoices", {
            "invoice_id": inv_id, "vendor_id": vendor_id,
            "vendor_invoice_number": f"{vendor_id[1:]}-{int(rng.integers(10_000, 99_999))}",
            "invoice_date": ctx.today, "due_date": due, "amount": amount, "account_id": account,
            "case_id": case_id, "tort_id": tort_id, "description": description,
            "journal_id": jid, "created_at": utc_ts(landing, rng, SYSTEM_HOURS),
        }, landing)
        for kind, details in anomalies:
            ctx.flag_anomaly(kind, SYSTEM, "ap_invoices", inv_id, related=jid,
                             amount_cents=amount, details=details, landing=landing)
        self.open_invoices[inv_id] = OpenInvoice(inv_id, vendor_id, amount, due, landing)
        return inv_id

    def _ap_payment_run(self) -> None:
        """Friday run: pay every entered invoice due within the next 7 days."""
        ctx, rng = self.ctx, self.ctx.rng
        horizon = ctx.today + timedelta(days=7)
        payable = [inv for inv in self.open_invoices.values()
                   if inv.available <= ctx.today and inv.due <= horizon]
        for inv in payable:
            del self.open_invoices[inv.invoice_id]
            pay_id = self._pay(inv)
            if rng.random() < C.DIRTY["duplicate_payment"]:
                lag = int(rng.choice([0, 0, 1, 3, 7]))
                ctx.schedule(ctx.today + timedelta(days=lag), self._duplicate_payment, inv, pay_id)

    def _pay(self, inv: OpenInvoice) -> str:
        ctx, rng = self.ctx, self.ctx.rng
        vendor_id, vendor_name, _, method, _, _ = C.VENDOR_BY_ID[inv.vendor_id]
        pay_id = ctx.next_id("PAY", 8)
        check_no = str(int(rng.integers(100_000, 999_999))) if method == "CHECK" else None
        jid = self.post_je(ctx.today, "AP", f"Payment to {vendor_name}",
                           [dr("2000", inv.amount, vendor_id=vendor_id), cr("1000", inv.amount, vendor_id=vendor_id)],
                           created_by="svc_ap_sync", reference_id=pay_id)
        ctx.emit(SYSTEM, "ap_payments", {
            "payment_id": pay_id, "invoice_id": inv.invoice_id, "vendor_id": vendor_id,
            "payment_date": ctx.today, "amount": inv.amount, "payment_method": method,
            "check_number": check_no, "journal_id": jid, "created_at": utc_ts(ctx.today, rng, SYSTEM_HOURS),
        })
        if method == "ACH":
            self.bank.post(OPERATING, -inv.amount, "ACH_DEBIT", f"ACH PMT {vendor_name.upper()}", vendor_name, pay_id)
        else:
            clears = ctx.today + timedelta(days=int(rng.integers(3, 11)))
            ctx.schedule(clears, self.bank.post, OPERATING, -inv.amount, "CHECK",
                         f"CHECK {check_no}", vendor_name, check_no)
        return pay_id

    def _duplicate_payment(self, inv: OpenInvoice, original_pay_id: str) -> None:
        dup = self._pay(inv)
        self.ctx.flag_anomaly("duplicate_vendor_payment", SYSTEM, "ap_payments", dup,
                              related=original_pay_id, amount_cents=inv.amount,
                              details=f"Invoice {inv.invoice_id} paid twice")

    # ------------------------------------------------------------------ case economics
    def post_settlement_finalized(self, s: dict, cost_balance: int) -> None:
        """ASC 606: recognize the fee only once the settlement is final and collectible."""
        dims = {"case_id": s["case_id"], "tort_id": s["tort_id"]}
        fee, costs, referral = s["fee_amount"], s["case_costs_reimbursed"], s["referral_fee_amount"]
        shortfall = cost_balance - costs
        lines = [dr("1100", fee + costs, **dims), cr("4000", fee, **dims), cr("1200", costs, **dims),
                 dr("5000", referral, **dims), cr("2300", referral, **dims)]
        if shortfall > 0:
            lines += [dr("5100", shortfall, memo="Unrecovered case costs", **dims), cr("1200", shortfall, **dims)]
        self.post_je(self.ctx.today, "SETTLEMENT", f"Settlement finalized {s['settlement_id']}", lines,
                     created_by="svc_case_sync", reference_id=s["settlement_id"])

    def post_trust_receipt(self, s: dict) -> None:
        dims = {"case_id": s["case_id"], "tort_id": s["tort_id"]}
        g = s["gross_amount"]
        self.post_je(self.ctx.today, "TRUST", f"Settlement funds received in trust {s['settlement_id']}",
                     [dr("1010", g, **dims), cr("2200", g, **dims)],
                     created_by="svc_trust_sync", reference_id=s["settlement_id"])

    def post_trust_transfer(self, s: dict) -> None:
        dims = {"case_id": s["case_id"], "tort_id": s["tort_id"]}
        amt = s["fee_amount"] + s["case_costs_reimbursed"]
        self.post_je(self.ctx.today, "TRUST", f"Fees and costs earned, trust to operating {s['settlement_id']}",
                     [dr("2200", amt, **dims), cr("1010", amt, **dims),
                      dr("1000", amt, **dims), cr("1100", amt, **dims)],
                     created_by="svc_trust_sync", reference_id=s["settlement_id"])

    def post_client_disbursement(self, s: dict) -> None:
        dims = {"case_id": s["case_id"], "tort_id": s["tort_id"]}
        net = s["net_to_client"]
        self.post_je(self.ctx.today, "TRUST", f"Client disbursement {s['settlement_id']}",
                     [dr("2200", net, **dims), cr("1010", net, **dims)],
                     created_by="svc_trust_sync", reference_id=s["settlement_id"])

    def post_referral_payment(self, s: dict, co_counsel: str) -> None:
        dims = {"case_id": s["case_id"], "tort_id": s["tort_id"]}
        amt = s["referral_fee_amount"]
        self.post_je(self.ctx.today, "AP", f"Referral fee to {co_counsel} {s['settlement_id']}",
                     [dr("2300", amt, **dims), cr("1000", amt, **dims)],
                     created_by="svc_ap_sync", reference_id=s["settlement_id"])

    def post_case_writeoff(self, case_id: str, tort_id: str, amount: int, reason: str) -> None:
        dims = {"case_id": case_id, "tort_id": tort_id}
        self.post_je(self.ctx.today, "CASE", f"Write off advanced costs, case {reason}",
                     [dr("5100", amount, **dims), cr("1200", amount, **dims)],
                     created_by="svc_case_sync", reference_id=case_id)

    # ------------------------------------------------------------------ funding / equity
    def post_cash_movement(self, source: str, description: str, debit_acct: str, credit_acct: str,
                           amount: int, reference_id: str) -> None:
        self.post_je(self.ctx.today, source, description, [dr(debit_acct, amount), cr(credit_acct, amount)],
                     created_by="svc_funding_sync" if source == "FUNDING" else "mchen", reference_id=reference_id)

    def record_interest_charge(self, month_end_date: date, amount: int) -> None:
        self._interest_accruals[month_end_date] = amount

    # ------------------------------------------------------------------ daily
    def step(self) -> None:
        ctx, rng, d = self.ctx, self.ctx.rng, self.ctx.today
        for vendor_id, amount, dom, desc in C.MONTHLY_BILLS:
            if d.day == dom:
                amt = cents(amount * (rng.uniform(0.9, 1.25) if vendor_id == "V034" else 1.0))
                self.create_invoice(vendor_id, amt, f"{desc} {period(d)}")
        if d.month == 1 and d.day == 2:
            self.create_invoice("V050", cents(C.ANNUAL_INSURANCE), f"Professional liability premium {d.year}")
            self.prepaid += cents(C.ANNUAL_INSURANCE)
        if is_business_day(d):
            for vid, p, lo, hi, desc in (("V060", 0.08, 200, 3_000, "Office supplies"),
                                         ("V061", 0.05, 80, 900, "Courier services"),
                                         ("V070", 0.06, 500, 6_000, "Travel - depositions and hearings"),
                                         ("V041", 0.03, 2_000, 15_000, "Consulting services")):
                if rng.random() < p:
                    self.create_invoice(vid, cents(rng.uniform(lo, hi)), desc)
        if d.weekday() == 4:
            self._ap_payment_run()
        if d in _payroll_dates(d):
            self._payroll()
        if d == month_end(d):
            close_day = add_business_days(d + timedelta(days=1), int(rng.integers(4, 8)))
            ctx.schedule(close_day, self._month_end_close, d)
        if rng.random() < C.DIRTY["unusual_je_per_day"]:
            self._unusual_entry()

    def _payroll(self) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        months = (ctx.today.year - ctx.start.year) * 12 + ctx.today.month - ctx.start.month
        gross = cents(C.PAYROLL_MONTHLY_GROSS / 2 * (1 + C.PAYROLL_MONTHLY_GROWTH) ** months
                      * rng.uniform(0.98, 1.03))
        taxes = cents(gross / 100 * C.PAYROLL_TAX_RATE)
        ref = ctx.next_id("PR", 4)
        self.post_je(ctx.today, "PAYROLL", f"Payroll {ctx.today}",
                     [dr("6000", gross), dr("6010", taxes), cr("1000", gross + taxes)],
                     created_by="svc_payroll", reference_id=ref)
        self.bank.post(OPERATING, -(gross + taxes), "ACH_DEBIT", "PAYFLOW PAYROLL", "Payflow Payroll Services", ref)

    def _month_end_close(self, me: date) -> None:
        """Manual close entries for month ``me``, posted several business days later."""
        rng = self.ctx.rng
        user = str(rng.choice(CLOSE_USERS))
        hours = (13, 22)
        entries: list[tuple[str, list[Line]]] = [
            ("Monthly depreciation", [dr("6700", cents(C.MONTHLY_DEPRECIATION)), cr("1510", cents(C.MONTHLY_DEPRECIATION))]),
        ]
        amort = min(self.prepaid, cents(C.ANNUAL_INSURANCE / 12))
        self.prepaid -= amort
        entries.append(("Insurance amortization", [dr("6400", amort), cr("1300", amort)]))
        interest = self._interest_accruals.pop(me, 0)
        entries.append(("Accrue facility interest", [dr("7000", interest), cr("2400", interest)]))
        fees = self.bank.take_month_fees()
        entries.append(("Bank service fees per statement",
                        [dr("6800", sum(fees.values())), cr("1000", fees["BA-OPER"]), cr("1010", fees["BA-IOLTA"])]))
        for desc, lines in entries:
            if sum(ln.debit for ln in lines):
                self.post_je(me, "CLOSE", f"{desc} {period(me)}", lines, created_by=user,
                             reference_id=f"CLOSE-{period(me)}", hours=hours)

    def _unusual_entry(self) -> None:
        """Large, round, off-hours manual entry with an odd account pairing."""
        ctx, rng = self.ctx, self.ctx.rng
        kind, debit, credit, desc = _UNUSUAL[int(rng.integers(len(_UNUSUAL)))]
        amount = cents(int(rng.integers(10, 81)) * 5_000)
        hours = (3, 9)  # ~11pm-5am US Eastern
        jid = self.post_je(ctx.today, "MANUAL", desc, [dr(debit, amount), cr(credit, amount)],
                           created_by=str(rng.choice(UNUSUAL_USERS)), hours=hours)
        ctx.flag_anomaly("unusual_journal_entry", SYSTEM, "gl_journal_entries", jid, amount_cents=amount,
                         details=f"{kind}: Dr {debit} / Cr {credit}, off-hours manual entry")


_UNUSUAL = (
    ("fictitious_revenue", "1100", "4000", "Fee true-up"),
    ("client_funds_to_income", "2200", "4100", "Reclass unclaimed balances"),
    ("capitalized_marketing", "1200", "5200", "Reclass marketing to case costs"),
    ("unsupported_cash_out", "6300", "1000", "Consulting - see partner"),
    ("writeoff_reversal", "1200", "5100", "Reverse prior write-offs"),
)

_MISCODE_POOL = ("5200", "6200", "6300", "6500", "6600")


def _miscode(correct: str, rng) -> str:
    pool = [a for a in _MISCODE_POOL if a != correct]
    return pool[int(rng.integers(len(pool)))]


def _payroll_dates(d: date) -> set[date]:
    """15th and last day of the month, rolled back to Friday when on a weekend."""
    out = set()
    for pay in (d.replace(day=15), month_end(d)):
        while not is_business_day(pay):
            pay -= timedelta(days=1)
        out.add(pay)
    return out
