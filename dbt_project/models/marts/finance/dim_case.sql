-- One row per case: claimant, tort, lifecycle milestones and settlement terms.
with cases as (select * from {{ ref('stg_case_management__cases') }}),
     m as (select * from {{ ref('int_case_milestones') }}),
     s as (select * from {{ ref('stg_case_management__settlements') }})
select
    c.case_id,
    c.claimant_id,
    cl.claimant_state,
    c.tort_id,
    t.tort_name,
    c.intake_date,
    cast(date_trunc('month', c.intake_date) as date) as intake_cohort_month,
    c.intake_date < cast('{{ var("sim_start") }}' as date) as is_migrated_case,
    c.lead_vendor_id,
    c.injury_severity,
    c.fee_pct,
    c.co_counsel,
    c.referral_pct,
    c.co_counsel is not null as has_co_counsel,
    m.current_stage,
    m.outcome,
    m.outcome is null as is_open,
    m.retained_date is not null as was_retained,
    m.retained_date,
    m.records_collection_date,
    m.filed_date,
    m.discovery_date,
    m.negotiation_date,
    m.resolved_date,
    s.settlement_id,
    s.settlement_status,
    s.gross_amount as gross_settlement,
    s.agreed_date as settlement_agreed_date,
    s.finalized_date as settlement_finalized_date,
    s.funded_date as settlement_funded_date,
    s.agreed_date - c.intake_date as days_to_settlement
from cases c
join {{ ref('stg_case_management__torts') }} t using (tort_id)
left join {{ ref('stg_case_management__claimants') }} cl using (claimant_id)
left join m using (case_id)
left join s using (case_id)
