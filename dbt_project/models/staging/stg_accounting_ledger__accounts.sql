{{ latest_record(source('accounting_ledger', 'chart_of_accounts'), 'account_id',
   ['account_id', 'account_name', 'account_type', 'normal_balance']) }}
