-- Empirical P(settle | tort, stage reached) among resolved cases, and average net fee per settlement.
-- Note: resolved-only rates are biased toward fast outcomes (right-censoring); Phase 6 replaces this.
with entered as (
    select distinct s.case_id, c.tort_id, s.stage
    from {{ ref('int_case_stage_spells') }} s
    join {{ ref('stg_case_management__cases') }} c using (case_id)
    where not s.is_terminal
),
outcomes as (
    select case_id, outcome from {{ ref('int_case_milestones') }} where outcome is not null
),
fees as (
    select tort_id, avg(fee_amount - referral_fee_amount) as avg_net_fee_per_settlement
    from {{ ref('stg_case_management__settlements') }}
    group by 1
)
select
    e.tort_id,
    e.stage,
    count(*) as resolved_cases,
    avg(case when o.outcome = 'settled' then 1.0 else 0.0 end) as p_settle,
    f.avg_net_fee_per_settlement
from entered e
join outcomes o using (case_id)
left join fees f using (tort_id)
group by e.tort_id, e.stage, f.avg_net_fee_per_settlement
