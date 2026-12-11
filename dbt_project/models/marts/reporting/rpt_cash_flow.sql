-- Monthly statement of cash flows, indirect method. Cash includes restricted IOLTA trust cash (ASC 230).
-- The opening (migration) entry is treated as beginning balances, not as cash flows.
with months as (select * from {{ ref('rpt_months') }}),
accounts as (select * from {{ ref('dim_account') }}),
activity as (
    select g.period, g.account_id, a.cash_flow_section, a.account_name,
           sum(g.net_debit) filter (where g.source <> 'OPENING') as flow_net_debit,
           sum(g.net_debit) as total_net_debit
    from {{ ref('fct_gl') }} g join accounts a using (account_id)
    group by 1, 2, 3, 4
),
flows as (
    select
        m.period, m.month_end, a.account_id, a.account_name, a.cash_flow_section,
        -coalesce(act.flow_net_debit, 0) as cash_effect
    from months m
    cross join accounts a
    left join activity act on act.period = m.period and act.account_id = a.account_id
    where a.cash_flow_section <> 'cash'
),
cash as (
    select m.period, m.month_end,
           sum(coalesce(sum(act.total_net_debit), 0)) over (order by m.period) as ending_cash
    from months m
    left join activity act on act.period = m.period and act.cash_flow_section = 'cash'
    group by m.period, m.month_end
),
sections as (
    select period, month_end,
        sum(cash_effect) filter (where cash_flow_section = 'net_income') as net_income,
        sum(cash_effect) filter (where cash_flow_section in ('net_income', 'operating_noncash', 'operating_working_capital')) as operating,
        sum(cash_effect) filter (where cash_flow_section = 'investing') as investing,
        sum(cash_effect) filter (where cash_flow_section = 'financing') as financing
    from flows group by 1, 2
),
lines as (
    select period, month_end, 'Operating' as section, 10 as line_order, null as account_id,
           'Net income' as line_item, net_income as amount
    from sections
    union all
    select period, month_end,
           case cash_flow_section when 'investing' then 'Investing' when 'financing' then 'Financing' else 'Operating' end,
           case cash_flow_section when 'operating_noncash' then 20 when 'operating_working_capital' then 30
                                  when 'investing' then 50 else 70 end,
           account_id,
           case cash_flow_section when 'operating_noncash' then 'Depreciation (non-cash)'
                                  when 'operating_working_capital' then 'Change in ' || account_name
                                  else account_name end,
           cash_effect
    from flows where cash_flow_section <> 'net_income'
    union all
    select s.period, s.month_end, 'Total', v.line_order, null, v.line_item, v.amount
    from sections s
    join cash c using (period),
    lateral (values
        (40, 'Net cash from operating activities', s.operating),
        (60, 'Net cash from investing activities', s.investing),
        (80, 'Net cash from financing activities', s.financing),
        (90, 'Net change in cash and restricted cash', s.operating + s.investing + s.financing),
        (91, 'Beginning cash and restricted cash', c.ending_cash - (s.operating + s.investing + s.financing)),
        (92, 'Ending cash and restricted cash', c.ending_cash)
    ) as v(line_order, line_item, amount)
)
select period, month_end, section, line_order, account_id, line_item, cast(amount as decimal(18, 2)) as amount
from lines
