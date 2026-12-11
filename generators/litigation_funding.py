"""Synthetic litigation-funding system: a revolving credit facility from a funder.

The firm draws when operating cash runs low, sweeps excess cash back on
Mondays, and pays interest monthly in arrears on the average daily balance.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

from generators import config as C
from generators.accounting_ledger import Ledger
from generators.bank_feed import OPERATING, BankFeed
from generators.common import Context, add_business_days, cents, is_business_day, month_end, period, utc_ts

SYSTEM = "litigation_funding"


class Funding:
    def __init__(self, ctx: Context, ledger: Ledger, bank: BankFeed) -> None:
        self.ctx = ctx
        self.ledger = ledger
        self.bank = bank
        self.outstanding = cents(C.OPENING["facility_balance"])
        self.limit = cents(C.FACILITY_LIMIT)
        self._interest_accrued = 0.0  # fractional cents for the current month

    def open(self) -> None:
        self.ctx.emit(SYSTEM, "credit_facilities", {
            "facility_id": C.FACILITY_ID, "funder_name": C.FUNDER_NAME, "commitment_amount": self.limit,
            "annual_rate": C.FACILITY_RATE, "origination_date": date(2023, 6, 1),
            "maturity_date": date(2028, 6, 1),
        })
        self._txn("opening_balance", self.outstanding, "Balance carried forward at system migration")

    def _txn(self, txn_type: str, amount: int, memo: str) -> str:
        ctx = self.ctx
        txn_id = ctx.next_id("FTX", 6)
        ctx.emit(SYSTEM, "facility_transactions", {
            "txn_id": txn_id, "facility_id": C.FACILITY_ID, "txn_type": txn_type,
            "txn_date": ctx.today, "amount": amount, "principal_balance_after": self.outstanding,
            "period": period(ctx.today), "memo": memo, "created_at": utc_ts(ctx.today, ctx.rng),
        })
        return txn_id

    def step(self) -> None:
        """End-of-day treasury: draw, sweep, distribute, accrue interest."""
        d = self.ctx.today
        cash = self.bank.balance[OPERATING]
        if is_business_day(d):
            if cash < cents(C.CASH_FLOOR):
                self._draw(cents(C.CASH_TARGET) - cash)
            elif d.weekday() == 0 and cash > cents(C.CASH_SWEEP_ABOVE) and self.outstanding > 0:
                self._repay(cash - cents(C.CASH_KEEP_AFTER_SWEEP))
            if d.month in (1, 4, 7, 10) and d == add_business_days(d.replace(day=1), 0):
                self._distribute()
        self._interest_accrued += self.outstanding * C.FACILITY_RATE / 365
        if d == month_end(d):
            self._month_end_interest()

    def _draw(self, need: int) -> None:
        step = cents(250_000)
        amount = min(math.ceil(need / step) * step, self.limit - self.outstanding)
        if amount <= 0:
            return
        self.outstanding += amount
        ref = self._txn("draw", amount, "Working capital draw")
        self.bank.post(OPERATING, amount, "WIRE_IN", "WIRE IN FACILITY ADVANCE", C.FUNDER_NAME, ref)
        self.ledger.post_cash_movement("FUNDING", "Facility draw", "1000", "2500", amount, ref)

    def _repay(self, excess: int) -> None:
        step = cents(50_000)
        amount = min((excess // step) * step, self.outstanding)
        if amount <= 0:
            return
        self.outstanding -= amount
        ref = self._txn("repayment", amount, "Cash sweep principal repayment")
        self.bank.post(OPERATING, -amount, "WIRE_OUT", "WIRE OUT FACILITY PAYDOWN", C.FUNDER_NAME, ref)
        self.ledger.post_cash_movement("FUNDING", "Facility principal repayment", "2500", "1000", amount, ref)

    def _distribute(self) -> None:
        cash = self.bank.balance[OPERATING]
        if cash < cents(C.CASH_SWEEP_ABOVE) or self.outstanding > self.limit * 0.5:
            return
        amount = (int((cash - cents(C.CASH_KEEP_AFTER_SWEEP)) * 0.8) // cents(10_000)) * cents(10_000)
        if amount <= 0:
            return
        ref = self.ctx.next_id("DIST", 4)
        self.bank.post(OPERATING, -amount, "WIRE_OUT", "PARTNER DISTRIBUTION", "Partners", ref)
        self.ledger.post_cash_movement("EQUITY", "Quarterly partner distribution", "3200", "1000", amount, ref)

    def _month_end_interest(self) -> None:
        me = self.ctx.today
        amount = int(round(self._interest_accrued))
        self._interest_accrued = 0.0
        if amount <= 0:
            return
        self._txn("interest_charge", amount, f"Interest {period(me)} at {C.FACILITY_RATE:.2%}")
        self.ledger.record_interest_charge(me, amount)
        pay_day = add_business_days((me + timedelta(days=10)), 0)
        self.ctx.schedule(pay_day, self._pay_interest, amount, period(me))

    def _pay_interest(self, amount: int, for_period: str) -> None:
        ref = self._txn("interest_payment", amount, f"Interest payment for {for_period}")
        self.bank.post(OPERATING, -amount, "WIRE_OUT", "WIRE OUT FACILITY INTEREST", C.FUNDER_NAME, ref)
        self.ledger.post_cash_movement("FUNDING", f"Facility interest paid {for_period}", "2400", "1000", amount, ref)
