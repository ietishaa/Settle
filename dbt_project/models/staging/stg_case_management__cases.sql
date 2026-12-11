{{ latest_record(source('case_management', 'cases'), 'case_id',
   ['case_id', 'claimant_id', 'tort_id', 'intake_date', 'lead_vendor_id', 'injury_severity',
    'fee_pct', 'co_counsel', 'referral_pct', 'created_at']) }}
