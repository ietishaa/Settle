-- One row per stage a case occupied: [stage_start, stage_end). stage_end is null for the current stage.
select
    e.case_id,
    e.event_id,
    e.to_stage as stage,
    e.event_date as stage_start,
    lead(e.event_date) over w as stage_end,
    lead(e.to_stage) over w as next_stage,
    e.to_stage in ('settled', 'dismissed', 'dropped') as is_terminal
from {{ ref('stg_case_management__case_stage_events') }} e
window w as (partition by e.case_id order by e.event_date, e.event_id)
