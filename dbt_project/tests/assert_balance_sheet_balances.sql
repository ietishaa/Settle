-- Assets = liabilities + equity at every month end.
select period,
       sum(amount) filter (where line_item = 'Total assets') as assets,
       sum(amount) filter (where line_item = 'Total liabilities and equity') as liabilities_and_equity
from {{ ref('rpt_balance_sheet') }}
group by period
having sum(amount) filter (where line_item = 'Total assets')
    <> sum(amount) filter (where line_item = 'Total liabilities and equity')
