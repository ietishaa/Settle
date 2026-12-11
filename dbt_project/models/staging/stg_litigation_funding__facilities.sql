{{ latest_record(source('litigation_funding', 'credit_facilities'), 'facility_id',
   ['facility_id', 'funder_name', 'commitment_amount', 'annual_rate', 'origination_date', 'maturity_date']) }}
