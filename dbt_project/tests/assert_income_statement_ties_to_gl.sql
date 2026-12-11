-- Net income on the income statement equals the GL's income-statement activity each month.
with rpt as (
    select period, amount from {{ ref('rpt_income_statement') }} where line_item = 'Net income'
),
gl as (
    select period, -sum(net_debit) as net_income from {{ ref('fct_gl') }}
    where statement = 'income_statement' group by period
)
select r.period, r.amount, g.net_income
from rpt r left join gl g using (period)
where r.amount <> coalesce(g.net_income, 0)
