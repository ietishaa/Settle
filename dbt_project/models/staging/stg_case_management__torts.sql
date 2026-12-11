{{ latest_record(source('case_management', 'torts'), 'tort_id',
   ['tort_id', 'tort_name', 'default_fee_pct', 'avg_settlement', 'status as tort_status']) }}
