-- Beginning cash each month equals prior month's ending cash, and ending cash equals GL cash (1000 + 1010).
with cf as (
    select period,
           sum(amount) filter (where line_item = 'Beginning cash and restricted cash') as beginning,
           sum(amount) filter (where line_item = 'Ending cash and restricted cash') as ending
    from {{ ref('rpt_cash_flow') }} group by period
),
gl_cash as (
    select m.period, sum(g.net_debit) as cash
    from {{ ref('rpt_months') }} m
    join {{ ref('fct_gl') }} g on g.entry_date <= m.month_end and g.account_id in ('1000', '1010')
    group by m.period
),
checks as (
    select cf.period, cf.beginning, cf.ending, g.cash,
           lag(cf.ending) over (order by cf.period) as prior_ending
    from cf join gl_cash g using (period)
)
select * from checks
where ending <> cash or (prior_ending is not null and beginning <> prior_ending)
