{{ latest_record(source('accounting_ledger', 'vendors'), 'vendor_id',
   ['vendor_id', 'vendor_name', 'category as vendor_category', 'payment_method',
    'payment_terms_days', 'default_account_id']) }}
