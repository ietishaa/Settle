-- First date each case reached each stage, plus its current stage and outcome.
with spells as (select * from {{ ref('int_case_stage_spells') }})
select
    case_id,
    min(stage_start) filter (where stage = 'retained') as retained_date,
    min(stage_start) filter (where stage = 'records_collection') as records_collection_date,
    min(stage_start) filter (where stage = 'filed') as filed_date,
    min(stage_start) filter (where stage = 'discovery') as discovery_date,
    min(stage_start) filter (where stage = 'settlement_negotiation') as negotiation_date,
    min(stage_start) filter (where is_terminal) as resolved_date,
    max(stage) filter (where stage_end is null) as current_stage,
    max(stage) filter (where is_terminal) as outcome
from spells
group by case_id
