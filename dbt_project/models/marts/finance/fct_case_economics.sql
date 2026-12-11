-- Unit economics per case: acquisition cost, advanced costs, recovery, fees and expected value.
with d as (select * from {{ ref('dim_case') }}),
     gl as (select * from {{ ref('int_case_gl_rollup') }}),
     mkt as (select * from {{ ref('int_case_marketing_allocation') }}),
     s as (select * from {{ ref('stg_case_management__settlements') }}),
     rates as (select * from {{ ref('int_stage_settlement_rates') }})
select
    d.case_id,
    d.tort_id,
    d.intake_date,
    d.intake_cohort_month,
    d.current_stage,
    d.outcome,
    d.is_open,
    d.was_retained,
    coalesce(mkt.marketing_cost_allocated, 0) as marketing_cost_allocated,
    coalesce(gl.costs_advanced, 0) as costs_advanced,
    coalesce(s.case_costs_reimbursed, 0) as costs_reimbursed,
    coalesce(gl.costs_written_off, 0) as costs_written_off,
    coalesce(gl.cost_receivable_balance, 0) as costs_outstanding,
    coalesce(s.gross_amount, 0) as gross_settlement,
    coalesce(gl.fee_revenue, 0) as fee_revenue,
    coalesce(gl.referral_fee_expense, 0) as referral_fee_expense,
    coalesce(gl.fee_revenue, 0) - coalesce(gl.referral_fee_expense, 0) as net_fee,
    coalesce(gl.fee_revenue, 0) - coalesce(gl.referral_fee_expense, 0)
        - coalesce(gl.costs_written_off, 0) - coalesce(mkt.marketing_cost_allocated, 0) as case_contribution,
    d.days_to_settlement,
    case
        when d.outcome = 'settled' then 1.0
        when d.outcome in ('dismissed', 'dropped') then 0.0
        else coalesce(r.p_settle, 0.0)
    end as p_settle,
    case
        when d.is_open then cast(coalesce(r.p_settle, 0) * coalesce(r.avg_net_fee_per_settlement, 0) as decimal(18, 2))
        else cast(0 as decimal(18, 2))
    end as expected_net_fee_open
from d
left join gl using (case_id)
left join mkt using (case_id)
left join s using (case_id)
left join rates r on r.tort_id = d.tort_id and r.stage = d.current_stage
