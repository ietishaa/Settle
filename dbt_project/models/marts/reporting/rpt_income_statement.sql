-- Monthly GAAP-style income statement (long format): account lines plus subtotals.
with months as (select * from {{ ref('rpt_months') }}),
accounts as (
    select *, row_number() over (partition by report_section order by account_id) as pos
    from {{ ref('dim_account') }} where statement = 'income_statement'
),
activity as (
    select period, account_id, sum(natural_amount) as amount
    from {{ ref('fct_gl') }} where statement = 'income_statement'
    group by 1, 2
),
closed as (select distinct period from {{ ref('fct_gl') }} where source = 'CLOSE'),
lines as (
    select
        m.period, m.month_start, a.report_section as section, a.account_id, a.account_name as line_item,
        case a.report_section
            when 'Revenue' then 100 when 'Other income' then 150 when 'Direct case costs' then 200
            when 'Marketing & lead generation' then 400 when 'Operating expenses' then 500
            when 'Interest expense' then 700 end + a.pos as line_order,
        coalesce(act.amount, 0) as amount
    from months m
    cross join accounts a
    left join activity act on act.period = m.period and act.account_id = a.account_id
),
totals as (
    select
        period, month_start,
        sum(amount) filter (where section in ('Revenue', 'Other income')) as revenue,
        sum(amount) filter (where section = 'Direct case costs') as direct_costs,
        sum(amount) filter (where section = 'Marketing & lead generation') as marketing,
        sum(amount) filter (where section = 'Operating expenses') as opex,
        sum(amount) filter (where section = 'Interest expense') as interest
    from lines group by 1, 2
),
subtotals as (
    select period, month_start, 'Total' as section, cast(null as varchar) as account_id, line_item, line_order, amount
    from totals,
    lateral (values
        ('Total revenue', 190, revenue),
        ('Total direct case costs', 290, direct_costs),
        ('Gross profit', 300, revenue - direct_costs),
        ('Total operating expenses', 590, opex),
        ('Operating income', 600, revenue - direct_costs - marketing - opex),
        ('Net income', 900, revenue - direct_costs - marketing - opex - interest)
    ) as v(line_item, line_order, amount)
)
select
    u.period, u.month_start, u.line_order,
    case when u.section = 'Total' then 'subtotal' else 'account' end as line_type,
    u.section, u.account_id, u.line_item,
    cast(u.amount as decimal(18, 2)) as amount,
    c.period is not null as is_closed
from (
    select period, month_start, section, account_id, line_item, line_order, amount from lines
    union all
    select period, month_start, section, account_id, line_item, line_order, amount from subtotals
) u
left join closed c using (period)
