{{ latest_record(source('accounting_ledger', 'ap_invoices'), 'invoice_id',
   ['invoice_id', 'vendor_id', 'vendor_invoice_number', 'invoice_date', 'due_date', 'amount',
    'account_id', 'case_id', 'tort_id', 'description', 'journal_id', 'created_at',
    '_landing_date as landed_date', '_landing_date - invoice_date as landing_lag_days']) }}
