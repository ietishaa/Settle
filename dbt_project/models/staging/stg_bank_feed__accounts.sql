{{ latest_record(source('bank_feed', 'bank_accounts'), 'bank_account_id',
   ['bank_account_id', 'account_name', 'account_type', 'bank_name', 'account_last4',
    'gl_account_id', 'opening_balance', 'opening_date']) }}
