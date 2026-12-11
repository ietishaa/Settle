{{ latest_record(source('litigation_funding', 'facility_transactions'), 'txn_id',
   ['txn_id', 'facility_id', 'txn_type', 'txn_date', 'amount', 'principal_balance_after',
    'period', 'memo', 'created_at']) }}
