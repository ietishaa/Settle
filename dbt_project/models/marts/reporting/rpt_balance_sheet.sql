-- Month-end balance sheet (long format). Retained earnings = cumulative net income.
with months as (select * from {{ ref('rpt_months') }}),
bs_accounts as (select * from {{ ref('dim_account') }} where statement = 'balance_sheet'),
activity as (
    select period, account_id, statement, sum(net_debit) as net_debit
    from {{ ref('fct_gl') }} group by 1, 2, 3
),
account_bal as (
    select
        m.period, m.month_end, a.account_id, a.account_name, a.account_type, a.report_section,
        sum(coalesce(act.net_debit, 0)) over (partition by a.account_id order by m.period) as net_debit_balance
    from months m
    cross join bs_accounts a
    left join activity act on act.period = m.period and act.account_id = a.account_id
),
earnings as (
    select
        m.period, m.month_end,
        -sum(coalesce(sum(act.net_debit), 0)) over (order by m.period) as cumulative_net_income
    from months m
    left join activity act on act.period = m.period and act.statement = 'income_statement'
    group by m.period, m.month_end
),
lines as (
    select period, month_end,
           case account_type when 'asset' then 'Assets' when 'liability' then 'Liabilities' else 'Equity' end as section,
           report_section as subsection, account_id, account_name as line_item,
           case when account_type = 'asset' then net_debit_balance else -net_debit_balance end as amount
    from account_bal
    union all
    select period, month_end, 'Equity', 'Equity', null, 'Retained earnings (cumulative net income)', cumulative_net_income
    from earnings
),
totals as (
    select period, month_end,
           sum(amount) filter (where section = 'Assets') as assets,
           sum(amount) filter (where section = 'Liabilities') as liabilities,
           sum(amount) filter (where section = 'Equity') as equity
    from lines group by 1, 2
)
select period, month_end, 'account' as line_type, section, subsection, account_id, line_item,
       cast(amount as decimal(18, 2)) as amount
from lines
union all
select period, month_end, 'subtotal', 'Total', null, null, line_item, cast(amount as decimal(18, 2))
from totals,
lateral (values
    ('Total assets', assets),
    ('Total liabilities', liabilities),
    ('Total equity', equity),
    ('Total liabilities and equity', liabilities + equity)
) as v(line_item, amount)
