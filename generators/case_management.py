"""Synthetic case-management system: claimants, cases, stage events and settlements.

Case stages advance once per business day with tort-specific hazards
(vectorized over all open cases). Entering a stage triggers the firm's
economics: lead-gen spend, advanced case costs, write-offs, and the
settlement -> trust -> disbursement chain.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import numpy as np

from generators import config as C
from generators.accounting_ledger import Ledger
from generators.bank_feed import OPERATING, TRUST, BankFeed, settlement_counterparty
from generators.common import Context, add_business_days, cents, is_business_day, utc_ts

SYSTEM = "case_management"
S = C.STAGE_IDX
NEGOTIATION, SETTLED, DISMISSED, DROPPED = S["settlement_negotiation"], S["settled"], S["dismissed"], S["dropped"]

# Lead volume trend over two years (relative change): newer torts grow, older ones fade.
LEAD_TREND = {"HAIR": 0.6, "AFFF": 0.3, "EARPL": -0.5, "HMESH": -0.2}

FIRST_NAMES = ("James", "Maria", "Robert", "Linda", "Michael", "Patricia", "David", "Jennifer", "William",
               "Elizabeth", "Carlos", "Aisha", "Thomas", "Susan", "Daniel", "Karen", "Anthony", "Nancy",
               "Marcus", "Lisa", "Kevin", "Angela", "Brian", "Denise", "Jose", "Tanya", "Gregory", "Monique",
               "Raymond", "Sharon", "Luis", "Brenda", "Darnell", "Pamela", "Steven", "Gloria", "Eric", "Yolanda")
LAST_NAMES = ("Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis", "Rodriguez",
              "Martinez", "Hernandez", "Lopez", "Wilson", "Anderson", "Thomas", "Taylor", "Moore", "Jackson",
              "Martin", "Lee", "Thompson", "White", "Harris", "Clark", "Lewis", "Robinson", "Walker", "Young",
              "Allen", "King", "Wright", "Scott", "Green", "Baker", "Adams", "Nelson", "Hill", "Campbell")
STATES = ("TX", "CA", "FL", "GA", "OH", "PA", "NC", "IL", "MI", "AL", "LA", "TN", "NY", "VA", "SC", "MO")
STATE_P = np.array([14, 12, 11, 7, 6, 6, 6, 5, 5, 5, 5, 4, 4, 4, 3, 3], dtype=float)
STATE_P /= STATE_P.sum()

# (vendor choices, probability, (lo, hi) dollars, (min, max) days after stage entry, description)
StageCost = tuple[tuple[str, ...], float, tuple[float, float], tuple[int, int], str]
STAGE_COSTS: dict[int, tuple[StageCost, ...]] = {
    S["records_collection"]: (
        (("V001", "V002", "V003"), 1.0, (45, 450), (5, 60), "Medical records retrieval"),
        (("V001", "V002", "V003"), 0.6, (45, 450), (20, 90), "Pharmacy / billing records"),
        (("V001", "V002", "V003"), 0.3, (45, 450), (30, 110), "Supplemental records request"),
    ),
    S["filed"]: (
        (("V004", "V004", "V005"), 1.0, (250, 405), (1, 7), "Filing fee"),
    ),
    S["discovery"]: (
        (("V006", "V007", "V008"), 0.8, (300, 2_800), (10, 120), "Expert review allocation"),
        (("V009", "V010"), 0.5, (250, 900), (20, 150), "Deposition / court reporter"),
    ),
    S["settlement_negotiation"]: (
        (("V011", "V012"), 0.7, (150, 650), (10, 90), "Lien resolution"),
    ),
}


@dataclass
class CaseInfo:
    case_id: str
    claimant_id: str
    tort: C.Tort
    fee_pct: float
    co_counsel: str | None
    referral_pct: float
    severity: int
    cost_balance: int = 0  # true advanced costs (cents), whether or not the books got it right


class CaseManagement:
    def __init__(self, ctx: Context, ledger: Ledger, bank: BankFeed, capacity: int = 80_000) -> None:
        self.ctx = ctx
        self.ledger = ledger
        self.bank = bank
        self.n = 0
        self.stage = np.zeros(capacity, dtype=np.int8)
        self.tort_idx = np.zeros(capacity, dtype=np.int8)
        self.cases: list[CaseInfo] = []
        bday_factor = 7 / 5  # stages only move on business days
        self.hazard = np.zeros((len(C.TORTS), len(C.STAGES)))
        for ti, t in enumerate(C.TORTS):
            for stage, days in t.mean_days.items():
                self.hazard[ti, S[stage]] = 1.0 / (days / bday_factor)

    # ------------------------------------------------------------------ setup
    def open(self) -> list[tuple[str, str, int]]:
        """Emit torts and the opening case inventory; returns (case_id, tort_id, cost) for the opening JE."""
        ctx, rng = self.ctx, self.ctx.rng
        for t in C.TORTS:
            ctx.emit(SYSTEM, "torts", {
                "tort_id": t.tort_id, "tort_name": t.name, "default_fee_pct": t.fee_pct,
                "avg_settlement": cents(t.avg_settlement), "status": "active",
            })
        stages = list(C.OPENING_STAGE_MIX)
        probs = np.array(list(C.OPENING_STAGE_MIX.values()))
        opening: list[tuple[str, str, int]] = []
        for ti, t in enumerate(C.TORTS):
            for _ in range(t.opening_cases):
                stage = S[stages[int(rng.choice(len(stages), p=probs))]]
                path = list(range(S["intake"], stage + 1))
                durations = [t.mean_days[C.STAGES[s]] * rng.uniform(0.5, 1.5) for s in path[:-1]]
                in_stage = t.mean_days[C.STAGES[stage]] * rng.uniform(0, 1)
                intake = ctx.today - timedelta(days=int(sum(durations) + in_stage) + 1)
                i = self._new_case(ti, intake, historical=True)
                d = intake
                for s, dur in zip(path[:-1], durations):
                    d += timedelta(days=max(1, int(dur)))
                    d = min(d, ctx.today - timedelta(days=1))
                    self._stage_event(i, s, s + 1, d, landing=ctx.today, recorded=d)
                    self.stage[i] = s + 1
                info = self.cases[i]
                info.cost_balance = sum(self._sample_costs_total(s) for s in path[1:-1])
                self._schedule_stage_costs(i, stage)
                if info.cost_balance:
                    opening.append((info.case_id, t.tort_id, info.cost_balance))
        return opening

    def _new_case(self, ti: int, intake: date, historical: bool = False) -> int:
        ctx, rng = self.ctx, self.ctx.rng
        t = C.TORTS[ti]
        claimant_id = ctx.next_id("CLM", 7)
        case_id = ctx.next_id("CASE", 7)
        created = datetime.combine(intake, time(15), tzinfo=timezone.utc) if historical else utc_ts(intake, rng)
        ctx.emit(SYSTEM, "claimants", {
            "claimant_id": claimant_id,
            "first_name": FIRST_NAMES[int(rng.integers(len(FIRST_NAMES)))],
            "last_name": LAST_NAMES[int(rng.integers(len(LAST_NAMES)))],
            "date_of_birth": date(1945, 1, 1) + timedelta(days=int(rng.integers(0, 365 * 57))),
            "state": STATES[int(rng.choice(len(STATES), p=STATE_P))],
            "created_at": created,
        })
        fee = t.fee_pct if rng.random() < 0.8 else float(rng.choice(C.FEE_PCT_CHOICES))
        co_counsel, referral = None, 0.0
        if rng.random() < t.referral_prob:
            co_counsel = C.CO_COUNSEL[int(rng.integers(len(C.CO_COUNSEL)))]
            referral = float(rng.choice((0.25, 0.33, 0.40, 0.50)))
        severity = int(rng.choice(5, p=C.SEVERITY_PROBS)) + 1
        ctx.emit(SYSTEM, "cases", {
            "case_id": case_id, "claimant_id": claimant_id, "tort_id": t.tort_id, "intake_date": intake,
            "lead_vendor_id": C.LEAD_VENDOR_BY_TORT[t.tort_id], "injury_severity": severity,
            "fee_pct": fee, "co_counsel": co_counsel, "referral_pct": referral, "created_at": created,
        })
        i = self.n
        self.n += 1
        self.stage[i] = S["intake"]
        self.tort_idx[i] = ti
        self.cases.append(CaseInfo(case_id, claimant_id, t, fee, co_counsel, referral, severity))
        self._stage_event(i, None, S["intake"], intake, landing=ctx.today, recorded=intake if historical else None)
        return i

    # ------------------------------------------------------------------ daily
    def step(self) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        self._intake()
        if not is_business_day(ctx.today):
            return
        hazard = self.hazard.copy()
        for ti, t in enumerate(C.TORTS):
            if ctx.day_index < t.settle_program_day:
                hazard[ti, NEGOTIATION] *= C.PRE_PROGRAM_SETTLE_FACTOR
        n = self.n
        u = rng.random(n)
        movers = np.nonzero(u < hazard[self.tort_idx[:n], self.stage[:n]])[0]
        for i in movers:
            self._advance(int(i))

    def _intake(self) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        weekday_factor = 1.0 if is_business_day(ctx.today) else 0.5
        progress = ctx.day_index / C.BACKFILL_DAYS
        for ti, t in enumerate(C.TORTS):
            trend = max(0.2, 1 + LEAD_TREND.get(t.tort_id, 0.0) * progress)
            leads = int(rng.poisson(t.leads_per_day * weekday_factor * trend))
            if not leads:
                continue
            for _ in range(leads):
                self._new_case(ti, ctx.today)
            spend = cents(leads * t.cost_per_lead * rng.uniform(0.85, 1.15))
            self.ledger.create_invoice(C.LEAD_VENDOR_BY_TORT[t.tort_id], spend,
                                       f"{leads} qualified leads - {t.name}", tort_id=t.tort_id)

    def _advance(self, i: int) -> None:
        rng = self.ctx.rng
        s = int(self.stage[i])
        t = self.cases[i].tort
        if s == S["intake"]:
            new = S["retained"] if rng.random() < t.retain_rate else DROPPED
        elif rng.random() < t.exit_prob[C.STAGES[s]]:
            new = DROPPED if s <= S["records_collection"] else DISMISSED
        else:
            new = s + 1  # negotiation + 1 == settled
        self._enter(i, new)

    def _enter(self, i: int, new: int) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        old = int(self.stage[i])
        landing = ctx.today
        if rng.random() < C.DIRTY["late_stage_event"]:
            landing = ctx.today + timedelta(days=int(rng.integers(*C.LATE_DAYS)))
        event_id = self._stage_event(i, old, new, ctx.today, landing=landing)
        if landing != ctx.today:
            ctx.flag_anomaly("late_arriving_record", SYSTEM, "case_stage_events", event_id,
                             related=self.cases[i].case_id, landing=landing,
                             details=f"Stage change {C.STAGES[old]}->{C.STAGES[new]} recorded {landing}")
        self.stage[i] = new
        info = self.cases[i]
        if new == SETTLED:
            self._agree_settlement(i)
        elif new in (DISMISSED, DROPPED):
            if info.cost_balance:
                self.ledger.post_case_writeoff(info.case_id, info.tort.tort_id, info.cost_balance, C.STAGES[new])
                info.cost_balance = 0
        else:
            self._schedule_stage_costs(i, new)

    def _stage_event(self, i: int, old: int | None, new: int, on: date, *, landing: date,
                     recorded: date | None = None) -> str:
        ctx = self.ctx
        event_id = ctx.next_id("EVT", 8)
        ctx.emit(SYSTEM, "case_stage_events", {
            "event_id": event_id, "case_id": self.cases[i].case_id,
            "from_stage": None if old is None else C.STAGES[old], "to_stage": C.STAGES[new],
            "event_date": on,
            "recorded_at": datetime.combine(recorded, time(16), tzinfo=timezone.utc) if recorded
            else utc_ts(landing, ctx.rng),
        }, landing)
        return event_id

    # ------------------------------------------------------------------ case costs
    def _sample_costs_total(self, stage: int) -> int:
        rng = self.ctx.rng
        return sum(cents(rng.uniform(*amt)) for _, p, amt, _, _ in STAGE_COSTS.get(stage, ())
                   if rng.random() < p)

    def _schedule_stage_costs(self, i: int, stage: int) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        for vendors, p, (lo, hi), (dmin, dmax), desc in STAGE_COSTS.get(stage, ()):
            if rng.random() < p:
                vendor = vendors[int(rng.integers(len(vendors)))]
                amount = cents(405) if vendor == "V004" else cents(rng.uniform(lo, hi))
                when = ctx.today + timedelta(days=int(rng.integers(dmin, dmax + 1)))
                ctx.schedule(when, self._bill_cost, i, stage, vendor, amount, desc)

    def _bill_cost(self, i: int, stage: int, vendor: str, amount: int, desc: str) -> None:
        """Vendor bills a case cost, unless the case has already left that stage's path."""
        if int(self.stage[i]) >= SETTLED:
            return
        info = self.cases[i]
        info.cost_balance += amount
        self.ledger.create_invoice(vendor, amount, f"{desc} - {info.case_id}",
                                   case_id=info.case_id, tort_id=info.tort.tort_id)

    # ------------------------------------------------------------------ settlements
    def _agree_settlement(self, i: int) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        info, t = self.cases[i], self.cases[i].tort
        sigma = t.settlement_sigma
        gross_dollars = t.avg_settlement * C.SEVERITY_FACTORS[info.severity] * rng.lognormal(-sigma**2 / 2, sigma)
        gross = cents(max(2_500, round(gross_dollars, -2)))
        fee = int(round(gross * info.fee_pct))
        s = {
            "settlement_id": ctx.next_id("SET", 6), "case_id": info.case_id, "tort_id": t.tort_id,
            "status": "agreed", "payer": settlement_counterparty(t.name), "gross_amount": gross,
            "fee_pct": info.fee_pct, "fee_amount": fee, "case_costs_reimbursed": None,
            "referral_fee_amount": int(round(fee * info.referral_pct)), "net_to_client": None,
            "agreed_date": ctx.today, "finalized_date": None, "funded_date": None,
        }
        self._emit_settlement(s)
        ctx.schedule(ctx.today + timedelta(days=int(rng.integers(*C.FINALIZE_LAG))), self._finalize, i, s)

    def _emit_settlement(self, s: dict) -> None:
        self.ctx.emit(SYSTEM, "settlements", {**s, "updated_at": utc_ts(self.ctx.today, self.ctx.rng)})

    def _finalize(self, i: int, s: dict) -> None:
        ctx, rng = self.ctx, self.ctx.rng
        info = self.cases[i]
        costs = min(info.cost_balance, s["gross_amount"] - s["fee_amount"])
        s.update(status="finalized", finalized_date=ctx.today, case_costs_reimbursed=costs,
                 net_to_client=s["gross_amount"] - s["fee_amount"] - costs)
        self._emit_settlement(s)
        self.ledger.post_settlement_finalized(s, info.cost_balance)
        info.cost_balance = 0
        ctx.schedule(ctx.today + timedelta(days=int(rng.integers(*C.FUNDING_LAG))), self._fund, i, dict(s))

    def _fund(self, i: int, s: dict) -> None:
        """QSF wires the gross into trust; fees move to operating; client and co-counsel get paid."""
        ctx, rng = self.ctx, self.ctx.rng
        gross, sid = s["gross_amount"], s["settlement_id"]
        deposit, kind = gross, None
        if rng.random() < C.DIRTY["deposit_mismatch"]:
            kind = str(rng.choice(["wire_fee_short", "wire_fee_short", "transposed_digits", "partial_holdback"]))
            deposit = _dirty_deposit(gross, kind, rng)
        ref = sid if rng.random() < 0.7 else None  # a third of QSF wires carry no usable reference
        txn = self.bank.post(TRUST, deposit, "WIRE_IN", f"WIRE IN {s['payer']}", s["payer"], ref)
        if kind:
            ctx.flag_anomaly("unmatched_bank_deposit", "bank_feed", "bank_transactions", txn, related=sid,
                             amount_cents=deposit - gross,
                             details=f"{kind}: deposit {deposit / 100:.2f} vs settlement gross {gross / 100:.2f}")
        if kind == "partial_holdback":
            ctx.schedule(ctx.today + timedelta(days=int(rng.integers(20, 46))), self._holdback_release, s, gross - deposit, txn)
        self.ledger.post_trust_receipt(s)
        s.update(status="funded", funded_date=ctx.today)
        self._emit_settlement(s)

        ctx.schedule(add_business_days(ctx.today, int(rng.integers(1, 4))), self._transfer_fees, s)
        if s["net_to_client"] > 0:
            ctx.schedule(add_business_days(ctx.today, int(rng.integers(2, 8))), self._disburse_client, i, s)
        if s["referral_fee_amount"] > 0:
            ctx.schedule(ctx.today + timedelta(days=int(rng.integers(5, 21))), self._pay_referral, i, s)

    def _holdback_release(self, s: dict, remainder: int, original_txn: str) -> None:
        txn = self.bank.post(TRUST, remainder, "WIRE_IN", f"WIRE IN {s['payer']} HOLDBACK", s["payer"], None)
        self.ctx.flag_anomaly("unmatched_bank_deposit", "bank_feed", "bank_transactions", txn,
                              related=s["settlement_id"], amount_cents=remainder,
                              details=f"Holdback release for deposit {original_txn}")

    def _transfer_fees(self, s: dict) -> None:
        amt = s["fee_amount"] + s["case_costs_reimbursed"]
        sid = s["settlement_id"]
        self.bank.post(TRUST, -amt, "BOOK_TRANSFER", "TRANSFER TO OPERATING - EARNED FEES", "Internal", sid)
        self.bank.post(OPERATING, amt, "BOOK_TRANSFER", "TRANSFER FROM IOLTA - EARNED FEES", "Internal", sid)
        self.ledger.post_trust_transfer(s)

    def _disburse_client(self, i: int, s: dict) -> None:
        info = self.cases[i]
        self.bank.post(TRUST, -s["net_to_client"], "CHECK", "CLIENT SETTLEMENT DISBURSEMENT",
                       f"Claimant {info.claimant_id}", s["settlement_id"])
        self.ledger.post_client_disbursement(s)

    def _pay_referral(self, i: int, s: dict) -> None:
        co = self.cases[i].co_counsel or "Co-counsel"
        self.bank.post(OPERATING, -s["referral_fee_amount"], "WIRE_OUT", "WIRE OUT REFERRAL FEE", co, s["settlement_id"])
        self.ledger.post_referral_payment(s, co)

    # ------------------------------------------------------------------ stats
    def stage_counts(self) -> dict[str, int]:
        counts = np.bincount(self.stage[: self.n], minlength=len(C.STAGES))
        return {C.STAGES[k]: int(v) for k, v in enumerate(counts)}


def _dirty_deposit(gross: int, kind: str, rng: np.random.Generator) -> int:
    if kind == "wire_fee_short":
        return gross - cents(rng.uniform(15, 45))
    if kind == "partial_holdback":
        return gross - int(round(gross * rng.uniform(0.05, 0.12)))
    digits = list(str(gross // 100))  # transpose two adjacent dollar digits
    for k in range(len(digits) - 1):
        if digits[k] != digits[k + 1]:
            digits[k], digits[k + 1] = digits[k + 1], digits[k]
            return int("".join(digits)) * 100 + gross % 100
    return gross + 90_000
