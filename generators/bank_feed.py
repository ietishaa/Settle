"""Synthetic bank feed: operating and IOLTA trust account transactions.

The bank is the firm's "real" cash. Other components post here when money
actually moves; the ledger records its own view separately, so reconciliation
later has genuine timing differences and exceptions to find.
"""
from __future__ import annotations

from datetime import timedelta

from generators import config as C
from generators.common import Context, cents

SYSTEM = "bank_feed"
OPERATING = "BA-OPER"
TRUST = "BA-IOLTA"


class BankFeed:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.balance = {OPERATING: cents(C.OPENING["cash_operating"]), TRUST: 0}
        self.month_fees: dict[str, int] = {OPERATING: 0, TRUST: 0}

    def open(self) -> None:
        """Emit bank account reference data on day one."""
        for acct_id, name, typ, bank, last4, gl in C.BANK_ACCOUNTS:
            self.ctx.emit(SYSTEM, "bank_accounts", {
                "bank_account_id": acct_id, "account_name": name, "account_type": typ,
                "bank_name": bank, "account_last4": last4, "gl_account_id": gl,
                "opening_balance": self.balance[acct_id], "opening_date": self.ctx.start,
            })

    def post(
        self,
        account: str,
        amount_cents: int,
        txn_type: str,
        description: str,
        counterparty: str,
        reference: str | None = None,
    ) -> str:
        """Post a signed transaction (credit > 0) dated today; returns its id."""
        txn_id = self.ctx.next_id("BTX", 8)
        self.balance[account] += amount_cents
        self.ctx.emit(SYSTEM, "bank_transactions", {
            "bank_txn_id": txn_id, "bank_account_id": account, "posted_date": self.ctx.today,
            "amount": amount_cents, "txn_type": txn_type, "description": description,
            "counterparty": counterparty, "reference": reference,
        })
        return txn_id

    def step(self) -> None:
        """Bank-originated activity: unidentified deposits and month-end service fees."""
        ctx, rng = self.ctx, self.ctx.rng
        if rng.random() < C.DIRTY["unidentified_deposit_per_day"]:
            self._unidentified_deposit()
        if (ctx.today + timedelta(days=1)).day == 1:
            for acct, (lo, hi) in ((OPERATING, (250, 650)), (TRUST, (40, 120))):
                fee = cents(rng.uniform(lo, hi))
                self.post(acct, -fee, "FEE", "MONTHLY ACCOUNT ANALYSIS FEE", "First Harbor Bank")
                self.month_fees[acct] = fee

    def _unidentified_deposit(self) -> None:
        """A wire nobody booked: either misdirected into trust (and later returned) or a stray operating credit."""
        ctx, rng = self.ctx, self.ctx.rng
        if rng.random() < 0.6:
            amt = cents(round(float(rng.uniform(8_000, 140_000)), -2))
            txn = self.post(TRUST, amt, "WIRE_IN", "WIRE IN QSF DISTRIBUTION", "UNKNOWN QSF ADMINISTRATOR")
            ctx.flag_anomaly("unmatched_bank_deposit", SYSTEM, "bank_transactions", txn,
                             amount_cents=amt, details="Misdirected trust wire with no matching settlement")
            ctx.schedule(ctx.today + timedelta(days=int(rng.integers(5, 16))), self._return_wire, amt, txn)
        else:
            amt = cents(rng.uniform(300, 25_000))
            txn = self.post(OPERATING, amt, "ACH_CREDIT", "MISC DEPOSIT", "UNIDENTIFIED")
            ctx.flag_anomaly("unmatched_bank_deposit", SYSTEM, "bank_transactions", txn,
                             amount_cents=amt, details="Unidentified operating deposit, never booked to GL")

    def _return_wire(self, amt: int, original_txn: str) -> None:
        txn = self.post(TRUST, -amt, "WIRE_OUT", "RETURN OF MISDIRECTED WIRE",
                        "UNKNOWN QSF ADMINISTRATOR", original_txn)
        self.ctx.flag_anomaly("unmatched_bank_deposit", SYSTEM, "bank_transactions", txn,
                              related=original_txn, amount_cents=-amt,
                              details="Return of misdirected trust wire")

    def take_month_fees(self) -> dict[str, int]:
        fees, self.month_fees = self.month_fees, {OPERATING: 0, TRUST: 0}
        return fees


def settlement_counterparty(tort_name: str) -> str:
    return f"{tort_name.upper()} SETTLEMENT QSF"


__all__ = ["BankFeed", "OPERATING", "TRUST", "settlement_counterparty"]
