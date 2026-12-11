-- General ledger at journal-line grain, enriched with header and account attributes.
select
    l.journal_id,
    l.line_no,
    e.entry_date,
    e.period,
    e.posted_at,
    e.posted_date,
    e.posted_date - e.entry_date as posting_lag_days,
    e.source,
    e.reference_id,
    e.description,
    e.created_by,
    e.source = 'MANUAL' as is_manual,
    l.account_id,
    a.account_name,
    a.account_type,
    a.statement,
    a.report_section,
    l.debit,
    l.credit,
    l.net_debit,
    l.net_debit * a.natural_sign as natural_amount,
    l.case_id,
    l.tort_id,
    l.vendor_id,
    l.memo,
    e.landed_date
from {{ ref('stg_accounting_ledger__journal_lines') }} l
join {{ ref('stg_accounting_ledger__journal_entries') }} e using (journal_id)
join {{ ref('dim_account') }} a using (account_id)
