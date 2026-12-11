{{ latest_record(source('accounting_ledger', 'ap_payments'), 'payment_id',
   ['payment_id', 'invoice_id', 'vendor_id', 'payment_date', 'amount', 'payment_method',
    'check_number', 'journal_id', 'created_at']) }}
