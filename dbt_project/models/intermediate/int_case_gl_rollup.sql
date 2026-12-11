-- Case-level economics straight from the ledger (only lines that carry a case_id).
select
    l.case_id,
    coalesce(sum(l.debit) filter (where l.account_id = '1200' and e.source in ('AP', 'OPENING')), 0) as costs_advanced,
    coalesce(sum(l.net_debit) filter (where l.account_id = '5100'), 0) as costs_written_off,
    coalesce(sum(-l.net_debit) filter (where l.account_id = '4000'), 0) as fee_revenue,
    coalesce(sum(l.net_debit) filter (where l.account_id = '5000'), 0) as referral_fee_expense,
    coalesce(sum(l.net_debit) filter (where l.account_id = '1200'), 0) as cost_receivable_balance
from {{ ref('stg_accounting_ledger__journal_lines') }} l
join {{ ref('stg_accounting_ledger__journal_entries') }} e using (journal_id)
where l.case_id is not null
group by l.case_id
