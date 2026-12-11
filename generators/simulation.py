"""Simulation engine wiring the four synthetic source systems together.

Runs are deterministic replays from ``SIM_START``: simulating to day D always
produces the same records, and only days in ``[emit_from, until]`` are
written. That makes backfill and daily incremental runs agree exactly and
makes re-running a day idempotent.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from generators import config as C
from generators.accounting_ledger import Ledger
from generators.bank_feed import BankFeed
from generators.case_management import CaseManagement
from generators.common import Context, Sink
from generators.litigation_funding import Funding


class Simulation:
    def __init__(self, data_dir: Path, emit_from: date | None, seed: int = C.SEED) -> None:
        data_dir = Path(data_dir)
        self.sink = Sink(data_dir / "raw", data_dir / "ground_truth", emit_from)
        self.ctx = Context(seed, C.SIM_START, self.sink)
        self.bank = BankFeed(self.ctx)
        self.ledger = Ledger(self.ctx, self.bank)
        self.funding = Funding(self.ctx, self.ledger, self.bank)
        self.cases = CaseManagement(self.ctx, self.ledger, self.bank)

    def run(self, until: date) -> None:
        d = C.SIM_START
        while d <= until:
            self._step(d)
            d += timedelta(days=1)

    def _step(self, d: date) -> None:
        ctx = self.ctx
        ctx.begin_day(d)
        if d == C.SIM_START:
            self.bank.open()
            self.ledger.open(self.cases.open())
            self.funding.open()
        ctx.run_tasks()
        self.cases.step()
        self.ledger.step()
        self.funding.step()
        self.bank.step()
        self.sink.flush(d)


def generate(until: date, emit_from: date | None, data_dir: Path, seed: int = C.SEED) -> Simulation:
    """Simulate through ``until`` and write partitions for ``emit_from..until``."""
    if until < C.SIM_START:
        raise ValueError(f"until {until} is before simulation start {C.SIM_START}")
    sim = Simulation(data_dir, emit_from, seed)
    sim.run(until)
    return sim
