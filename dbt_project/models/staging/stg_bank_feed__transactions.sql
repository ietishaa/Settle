{{ latest_record(source('bank_feed', 'bank_transactions'), 'bank_txn_id',
   ['bank_txn_id', 'bank_account_id', 'posted_date', 'amount', 'txn_type', 'description',
    'counterparty', 'reference']) }}
