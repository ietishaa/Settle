-- The source is a CDC feed (agreed -> finalized -> funded); keep each settlement's latest state.
with ranked as (
    select
        *,
        row_number() over (
            partition by settlement_id
            order by case status when 'funded' then 3 when 'finalized' then 2 else 1 end desc, updated_at desc
        ) as _rn
    from {{ source('case_management', 'settlements') }}
)
select
    settlement_id, case_id, tort_id, status as settlement_status, payer,
    gross_amount, fee_pct, fee_amount, case_costs_reimbursed, referral_fee_amount, net_to_client,
    agreed_date, finalized_date, funded_date, updated_at
from ranked
where _rn = 1
