{{ latest_record(source('case_management', 'case_stage_events'), 'event_id',
   ['event_id', 'case_id', 'from_stage', 'to_stage', 'event_date', 'recorded_at',
    '_landing_date as landed_date', '_landing_date - event_date as landing_lag_days']) }}
