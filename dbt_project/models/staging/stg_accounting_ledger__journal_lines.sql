{{ latest_record(source('accounting_ledger', 'gl_journal_lines'), 'journal_id, line_no',
   ['journal_id', 'line_no', 'account_id', 'debit', 'credit', 'debit - credit as net_debit',
    'case_id', 'tort_id', 'vendor_id', 'memo']) }}
