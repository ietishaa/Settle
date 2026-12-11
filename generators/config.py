"""Static configuration for the synthetic mass-tort law firm.

Every name here is fictional. Amounts are in dollars unless a name ends in
``_cents``; the simulation itself works in integer cents.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

SEED = 20241201
SIM_START = date(2024, 12, 1)
BACKFILL_DAYS = 730  # 2024-12-01 .. 2026-11-30
FIRM_NAME = "Northgate Mass Tort Partners LLP"

SOURCE_SYSTEMS = ("case_management", "accounting_ledger", "litigation_funding", "bank_feed")

# --- Case lifecycle -----------------------------------------------------------
STAGES = (
    "intake",
    "retained",
    "records_collection",
    "filed",
    "discovery",
    "settlement_negotiation",
    "settled",
    "dismissed",
    "dropped",
)
STAGE_IDX = {s: i for i, s in enumerate(STAGES)}
N_ACTIVE_STAGES = 6  # intake .. settlement_negotiation
TERMINAL_STAGES = ("settled", "dismissed", "dropped")

# Opening inventory: share of pre-existing cases by stage on SIM_START.
OPENING_STAGE_MIX = {
    "retained": 0.04,
    "records_collection": 0.22,
    "filed": 0.24,
    "discovery": 0.32,
    "settlement_negotiation": 0.18,
}


@dataclass(frozen=True)
class Tort:
    """Parameters for one mass tort."""

    tort_id: str
    name: str
    leads_per_day: float
    cost_per_lead: int
    retain_rate: float
    avg_settlement: int
    settlement_sigma: float
    fee_pct: float
    referral_prob: float
    mean_days: dict[str, int]  # mean calendar days spent in each active stage
    exit_prob: dict[str, float]  # P(leave as dropped/dismissed) when leaving a stage
    settle_program_day: int  # sim day the global settlement program opens
    opening_cases: int


_EXITS_DEFAULT = {
    "retained": 0.03,
    "records_collection": 0.10,
    "filed": 0.03,
    "discovery": 0.06,
    "settlement_negotiation": 0.07,
}

TORTS: tuple[Tort, ...] = (
    Tort("HMESH", "Hernia Mesh", 5.0, 350, 0.45, 45_000, 0.55, 0.35, 0.25,
         {"intake": 4, "retained": 20, "records_collection": 90, "filed": 120,
          "discovery": 240, "settlement_negotiation": 150},
         _EXITS_DEFAULT, 0, 1400),
    Tort("TALC", "Talc Products", 3.0, 900, 0.35, 110_000, 0.70, 0.40, 0.30,
         {"intake": 5, "retained": 25, "records_collection": 120, "filed": 200,
          "discovery": 400, "settlement_negotiation": 300},
         {**_EXITS_DEFAULT, "discovery": 0.09}, 420, 900),
    Tort("HAIR", "Hair Relaxer", 6.0, 600, 0.30, 75_000, 0.65, 0.38, 0.20,
         {"intake": 5, "retained": 25, "records_collection": 110, "filed": 180,
          "discovery": 360, "settlement_negotiation": 260},
         {**_EXITS_DEFAULT, "records_collection": 0.14}, 560, 700),
    Tort("EARPL", "Military Earplugs", 4.0, 200, 0.55, 24_000, 0.45, 0.33, 0.15,
         {"intake": 3, "retained": 15, "records_collection": 45, "filed": 60,
          "discovery": 90, "settlement_negotiation": 60},
         {**_EXITS_DEFAULT, "settlement_negotiation": 0.04}, 0, 1100),
    Tort("AFFF", "Firefighting Foam (AFFF)", 3.0, 1100, 0.25, 150_000, 0.80, 0.40, 0.35,
         {"intake": 6, "retained": 30, "records_collection": 130, "filed": 210,
          "discovery": 380, "settlement_negotiation": 240},
         {**_EXITS_DEFAULT, "records_collection": 0.16}, 300, 500),
    Tort("HERB", "Herbicide (Glyphosate)", 3.0, 700, 0.30, 95_000, 0.70, 0.38, 0.25,
         {"intake": 5, "retained": 25, "records_collection": 100, "filed": 160,
          "discovery": 300, "settlement_negotiation": 200},
         _EXITS_DEFAULT, 120, 700),
)
TORT_BY_ID = {t.tort_id: t for t in TORTS}

# Settlement hazard multiplier before a tort's settlement program opens.
PRE_PROGRAM_SETTLE_FACTOR = 0.15
FEE_PCT_CHOICES = (0.33, 0.35, 0.38, 0.40)
CO_COUNSEL = (
    "Brightwater Injury Law", "Calder & Voss", "Hollins Trial Group",
    "Pemberton Legal", "Sable Ridge Law",
)
SEVERITY_FACTORS = {1: 0.5, 2: 0.75, 3: 1.0, 4: 1.45, 5: 2.1}
SEVERITY_PROBS = (0.15, 0.30, 0.30, 0.17, 0.08)

# Case cost lags (days): agreement -> finalized (release + liens), finalized -> funded.
FINALIZE_LAG = (20, 60)
FUNDING_LAG = (15, 75)

# --- Chart of accounts --------------------------------------------------------
# (account_id, name, type, normal_balance)
CHART_OF_ACCOUNTS: tuple[tuple[str, str, str, str], ...] = (
    ("1000", "Cash - Operating", "asset", "debit"),
    ("1010", "Cash - IOLTA Client Trust", "asset", "debit"),
    ("1100", "Settlement Fees Receivable", "asset", "debit"),
    ("1200", "Client Cost Receivable (Advanced Case Costs)", "asset", "debit"),
    ("1300", "Prepaid Expenses", "asset", "debit"),
    ("1500", "Furniture & Equipment", "asset", "debit"),
    ("1510", "Accumulated Depreciation", "asset", "credit"),
    ("2000", "Accounts Payable", "liability", "credit"),
    ("2100", "Accrued Expenses", "liability", "credit"),
    ("2200", "Client Trust Liability", "liability", "credit"),
    ("2300", "Referral Fees Payable", "liability", "credit"),
    ("2400", "Accrued Interest Payable", "liability", "credit"),
    ("2500", "Litigation Funding Facility", "liability", "credit"),
    ("3000", "Partners' Capital", "equity", "credit"),
    ("3100", "Retained Earnings", "equity", "credit"),
    ("3200", "Partner Distributions", "equity", "debit"),
    ("4000", "Contingency Fee Revenue", "revenue", "credit"),
    ("4100", "Other Income", "revenue", "credit"),
    ("5000", "Referral Fee Expense (Co-Counsel)", "expense", "debit"),
    ("5100", "Case Cost Write-offs", "expense", "debit"),
    ("5200", "Marketing & Lead Generation", "expense", "debit"),
    ("6000", "Salaries & Wages", "expense", "debit"),
    ("6010", "Payroll Taxes & Benefits", "expense", "debit"),
    ("6100", "Rent & Occupancy", "expense", "debit"),
    ("6200", "Software & Technology", "expense", "debit"),
    ("6300", "Professional Fees", "expense", "debit"),
    ("6400", "Insurance", "expense", "debit"),
    ("6500", "Office & Administrative", "expense", "debit"),
    ("6600", "Travel", "expense", "debit"),
    ("6700", "Depreciation Expense", "expense", "debit"),
    ("6800", "Bank Fees", "expense", "debit"),
    ("7000", "Interest Expense - Litigation Funding", "expense", "debit"),
)
ACCOUNT_IDS = frozenset(a[0] for a in CHART_OF_ACCOUNTS)

# --- Vendors ------------------------------------------------------------------
# (vendor_id, name, category, payment_method, terms_days, default_account)
VENDORS: tuple[tuple[str, str, str, str, int, str], ...] = (
    ("V001", "Recordline Retrieval Services", "records_retrieval", "ACH", 30, "1200"),
    ("V002", "MedChart Copy Co", "records_retrieval", "CHECK", 30, "1200"),
    ("V003", "Keystone Records Group", "records_retrieval", "ACH", 15, "1200"),
    ("V004", "US District Court Clerk", "court_fees", "ACH", 15, "1200"),
    ("V005", "State Court E-Filing", "court_fees", "ACH", 15, "1200"),
    ("V006", "Halcyon Medical Experts", "expert", "ACH", 30, "1200"),
    ("V007", "Ridgeway Toxicology Consulting", "expert", "CHECK", 30, "1200"),
    ("V008", "Corbel Epidemiology Partners", "expert", "ACH", 30, "1200"),
    ("V009", "Verity Court Reporting", "court_reporter", "ACH", 30, "1200"),
    ("V010", "Atlas Deposition Services", "court_reporter", "CHECK", 30, "1200"),
    ("V011", "Clearpath Lien Resolution", "lien_resolution", "ACH", 30, "1200"),
    ("V012", "Medicare Lien Advisors", "lien_resolution", "ACH", 30, "1200"),
    ("V020", "Signal Lead Partners", "lead_generation", "ACH", 15, "5200"),
    ("V021", "ClaimReach Media", "lead_generation", "ACH", 15, "5200"),
    ("V022", "Beacon Intake Marketing", "lead_generation", "ACH", 15, "5200"),
    ("V030", "Harborview Office Properties", "rent", "ACH", 5, "6100"),
    ("V031", "CaseVault SaaS", "software", "ACH", 30, "6200"),
    ("V032", "LedgerLoop Accounting Cloud", "software", "ACH", 30, "6200"),
    ("V033", "Nimbus Cloud Hosting", "software", "ACH", 30, "6200"),
    ("V034", "Discoveria eDiscovery", "software", "ACH", 30, "6200"),
    ("V040", "Whitlock CPA Group", "professional_services", "CHECK", 30, "6300"),
    ("V041", "Ostrander Consulting", "professional_services", "ACH", 30, "6300"),
    ("V050", "Granite Professional Liability", "insurance", "ACH", 30, "1300"),
    ("V060", "Paperline Office Supply", "office", "ACH", 30, "6500"),
    ("V061", "Metro Courier", "office", "CHECK", 15, "6500"),
    ("V070", "Skyway Corporate Travel", "travel", "ACH", 15, "6600"),
)
VENDOR_BY_ID = {v[0]: v for v in VENDORS}
LEAD_VENDOR_BY_TORT = {
    "HMESH": "V020", "TALC": "V021", "HAIR": "V022",
    "EARPL": "V020", "AFFF": "V021", "HERB": "V022",
}

# Recurring monthly AP bills: (vendor_id, amount, day_of_month, description)
MONTHLY_BILLS = (
    ("V030", 78_500, 1, "Office rent"),
    ("V031", 18_000, 3, "Case management platform subscription"),
    ("V032", 4_200, 3, "Accounting platform subscription"),
    ("V033", 6_500, 5, "Cloud hosting"),
    ("V034", 12_000, 8, "eDiscovery hosting"),
    ("V040", 9_500, 10, "Outsourced accounting and tax"),
)
ANNUAL_INSURANCE = 186_000  # billed each January, amortized monthly from prepaid

# --- Firm operations ----------------------------------------------------------
PAYROLL_MONTHLY_GROSS = 900_000
PAYROLL_MONTHLY_GROWTH = 0.006
PAYROLL_TAX_RATE = 0.18
MONTHLY_DEPRECIATION = 6_500
OPENING = {
    "cash_operating": 2_500_000,
    "prepaid": 15_500,
    "fixed_assets": 420_000,
    "accum_depreciation": 96_000,
    "facility_balance": 8_000_000,
}

# --- Litigation funding facility ----------------------------------------------
FACILITY_ID = "FAC-001"
FUNDER_NAME = "Meridian Litigation Capital"
FACILITY_LIMIT = 25_000_000
FACILITY_RATE = 0.14
CASH_FLOOR = 1_500_000  # draw when operating cash falls below
CASH_TARGET = 3_000_000  # draw up to this
CASH_SWEEP_ABOVE = 6_000_000  # repay when operating cash exceeds (Mondays)
CASH_KEEP_AFTER_SWEEP = 4_000_000

BANK_ACCOUNTS = (
    ("BA-OPER", "Operating Account", "operating", "First Harbor Bank", "4417", "1000"),
    ("BA-IOLTA", "IOLTA Client Trust Account", "iolta_trust", "First Harbor Bank", "9902", "1010"),
)

# --- Dirty data injection rates ----------------------------------------------
DIRTY = {
    "late_stage_event": 0.02,
    "late_invoice": 0.02,
    "missing_case_id": 0.015,
    "miscoded_account": 0.01,
    "duplicate_payment": 0.008,
    "deposit_mismatch": 0.025,
    "unidentified_deposit_per_day": 1 / 25,
    "unusual_je_per_day": 0.016,
}
LATE_DAYS = (3, 12)
