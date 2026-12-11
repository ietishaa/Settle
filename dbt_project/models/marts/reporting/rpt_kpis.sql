-- KPI framework (long format): one row per period x KPI x dimension ('firm' or a tort_id).
-- Percentages are 0-100. Money is USD.
with months as (select * from {{ ref('rpt_months') }}),
gl as (select * from {{ ref('fct_gl') }}),
settlements as (select * from {{ ref('stg_case_management__settlements') }}),
cases as (select * from {{ ref('dim_case') }}),

-- revenue & profitability --------------------------------------------------------
tort_pl as (
    select period, tort_id,
           sum(natural_amount) filter (where account_id = '4000') as revenue,
           sum(natural_amount) filter (where account_id = '5000') as referral,
           sum(natural_amount) filter (where account_id = '5100') as writeoffs,
           sum(natural_amount) filter (where account_id = '5200') as marketing
    from gl where tort_id is not null group by 1, 2
),
firm_pl as (
    select period,
           sum(natural_amount) filter (where account_id = '4000') as revenue,
           sum(natural_amount) filter (where account_type = 'revenue')
             - sum(natural_amount) filter (where account_type = 'expense') as net_income,
           sum(natural_amount) filter (where account_id = '4000')
             - coalesce(sum(natural_amount) filter (where account_id in ('5000', '5100', '5200')), 0) as contribution,
           sum(natural_amount) filter (where account_id = '5200') as marketing
    from gl group by 1
),
retained as (
    select strftime(e.event_date, '%Y-%m') as period, c.tort_id, count(*) as n
    from {{ ref('stg_case_management__case_stage_events') }} e join cases c using (case_id)
    where e.to_stage = 'retained' group by 1, 2
),
finalized as (
    select strftime(finalized_date, '%Y-%m') as period, tort_id,
           sum(gross_amount) as gross, sum(case_costs_reimbursed) as reimbursed
    from settlements where finalized_date is not null group by 1, 2
),
writeoffs as (
    select period, tort_id, sum(debit) as written_off
    from gl where account_id = '5100' and source in ('CASE', 'SETTLEMENT') group by 1, 2
),
recovery as (
    select coalesce(f.period, w.period) as period, coalesce(f.tort_id, w.tort_id) as tort_id,
           coalesce(f.reimbursed, 0) as reimbursed, coalesce(w.written_off, 0) as written_off
    from finalized f full outer join writeoffs w on f.period = w.period and f.tort_id = w.tort_id
),
agreed as (
    select strftime(s.agreed_date, '%Y-%m') as period, s.tort_id, avg(s.agreed_date - c.intake_date) as days
    from settlements s join cases c using (case_id) group by 1, 2
),

-- pipeline expected value at each month end ----------------------------------------
open_at_month_end as (
    select m.period, c.tort_id, sp.stage
    from months m
    join {{ ref('int_case_stage_spells') }} sp
      on sp.stage_start <= m.month_end and (sp.stage_end is null or sp.stage_end > m.month_end)
    join cases c using (case_id)
    where not sp.is_terminal and sp.stage <> 'intake'
),
pipeline as (
    select o.period, o.tort_id, sum(r.p_settle * r.avg_net_fee_per_settlement) as ev, count(*) as open_cases
    from open_at_month_end o
    join {{ ref('int_stage_settlement_rates') }} r on r.tort_id = o.tort_id and r.stage = o.stage
    group by 1, 2
),

-- treasury --------------------------------------------------------------------------
operating_cash as (
    select m.period,
           (select c.running_balance from {{ ref('fct_cash') }} c
            where c.bank_account_type = 'operating' and c.posted_date <= m.month_end
            order by c.posted_date desc, c.bank_txn_id desc limit 1) as cash
    from months m
),
facility as (
    select m.period,
           (select t.principal_balance_after from {{ ref('stg_litigation_funding__facility_transactions') }} t
            where t.txn_date <= m.month_end order by t.txn_date desc, t.txn_id desc limit 1) as outstanding,
           (select max(commitment_amount) from {{ ref('stg_litigation_funding__facilities') }}) as commitment
    from months m
),
burn as (
    select period,
           avg(outflows) over (order by period rows between 2 preceding and current row) as avg_monthly_outflows
    from (
        select m.period, coalesce(sum(-c.amount), 0) as outflows
        from months m
        left join {{ ref('fct_cash') }} c
          on strftime(c.posted_date, '%Y-%m') = m.period and c.bank_account_type = 'operating' and c.amount < 0
         and c.cash_category not in ('funding_repayment', 'partner_distribution', 'trust_transfer')
        group by m.period
    ) x
),
receivables as (
    select m.period, m.days_in_month,
           sum(g.net_debit) filter (where g.account_id = '1100' and g.entry_date <= m.month_end) as ar_balance,
           sum(g.debit) filter (where g.account_id = '1100' and g.period = m.period and not g.is_manual) as ar_billed
    from months m cross join gl g
    where g.account_id = '1100'
    group by 1, 2
),
funded as (
    select strftime(funded_date, '%Y-%m') as period, avg(funded_date - finalized_date) as days
    from settlements where funded_date is not null group by 1
),

-- close & data quality --------------------------------------------------------------
close_done as (
    select period, max(posted_date) as close_posted_date from gl where source = 'CLOSE' group by 1
),
close_cycle as (
    select m.period, count(d.date_day) as business_days
    from months m
    join close_done c using (period)
    join {{ ref('dim_date') }} d on d.date_day > m.month_end and d.date_day <= c.close_posted_date and d.is_business_day
    group by 1
),
validation as (
    select strftime(business_date, '%Y-%m') as period,
           100.0 * avg(case when passed then 1 else 0 end) as pct
    from {{ ref('int_record_validation') }} group by 1
),

kpis as (
    select period, 'revenue' as kpi, 'firm' as dimension, revenue as value, 'usd' as unit from firm_pl
    union all select period, 'revenue', tort_id, revenue, 'usd' from tort_pl
    union all select period, 'net_income', 'firm', net_income, 'usd' from firm_pl
    union all select period, 'net_margin_pct', 'firm', 100.0 * net_income / nullif(revenue, 0), 'pct' from firm_pl
    union all select period, 'contribution_margin_pct', 'firm', 100.0 * contribution / nullif(revenue, 0), 'pct' from firm_pl
    union all select period, 'contribution_margin_pct', tort_id,
        100.0 * (coalesce(revenue, 0) - coalesce(referral, 0) - coalesce(writeoffs, 0) - coalesce(marketing, 0))
              / nullif(revenue, 0), 'pct' from tort_pl
    union all select period, 'gross_settlement_volume', 'firm', sum(gross), 'usd' from finalized group by 1
    union all select period, 'gross_settlement_volume', tort_id, gross, 'usd' from finalized
    union all select f.period, 'cost_per_signed_case', 'firm', f.marketing / nullif(sum(r.n), 0), 'usd'
        from firm_pl f join retained r using (period) group by f.period, f.marketing
    union all select t.period, 'client_acquisition_cost', t.tort_id, t.marketing / nullif(r.n, 0), 'usd'
        from tort_pl t join retained r using (period, tort_id)
    union all select period, 'case_cost_recovery_rate_pct', 'firm',
        100.0 * sum(reimbursed) / nullif(sum(reimbursed) + sum(written_off), 0), 'pct' from recovery group by 1
    union all select period, 'case_cost_recovery_rate_pct', tort_id,
        100.0 * reimbursed / nullif(reimbursed + written_off, 0), 'pct' from recovery
    union all select period, 'avg_days_to_settlement', 'firm',
        (select avg(s.agreed_date - c.intake_date) from settlements s join cases c using (case_id)
         where strftime(s.agreed_date, '%Y-%m') = a.period), 'days' from (select distinct period from agreed) a
    union all select period, 'avg_days_to_settlement', tort_id, days, 'days' from agreed
    union all select period, 'pipeline_expected_value', 'firm', sum(ev), 'usd' from pipeline group by 1
    union all select period, 'pipeline_expected_value', tort_id, ev, 'usd' from pipeline
    union all select period, 'open_cases', 'firm', sum(open_cases), 'count' from pipeline group by 1
    union all select o.period, 'operating_cash', 'firm', o.cash, 'usd' from operating_cash o
    union all select o.period, 'cash_runway_months', 'firm',
        (o.cash + f.commitment - f.outstanding) / nullif(b.avg_monthly_outflows, 0), 'months'
        from operating_cash o join facility f using (period) join burn b using (period)
    union all select period, 'facility_outstanding', 'firm', outstanding, 'usd' from facility
    union all select period, 'facility_utilization_pct', 'firm', 100.0 * outstanding / nullif(commitment, 0), 'pct' from facility
    union all select period, 'dso_settlements_days', 'firm', ar_balance / nullif(ar_billed, 0) * days_in_month, 'days' from receivables
    union all select period, 'avg_days_finalized_to_funded', 'firm', days, 'days' from funded
    union all select period, 'close_cycle_business_days', 'firm', business_days, 'business_days' from close_cycle
    union all select period, 'pct_records_passing_validation', 'firm', pct, 'pct' from validation
)
select k.period, k.kpi, k.dimension, cast(k.value as double) as value, k.unit
from kpis k
join months m using (period)
where k.value is not null
