{{ latest_record(source('case_management', 'claimants'), 'claimant_id',
   ['claimant_id', 'first_name', 'last_name', 'date_of_birth', 'state as claimant_state', 'created_at']) }}
