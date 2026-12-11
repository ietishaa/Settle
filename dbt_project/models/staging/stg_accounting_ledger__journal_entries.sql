{{ latest_record(source('accounting_ledger', 'gl_journal_entries'), 'journal_id',
   ['journal_id', 'entry_date', 'period', 'posted_at', 'cast(posted_at as date) as posted_date',
    'source', 'reference_id', 'description', 'created_by', '_landing_date as landed_date']) }}
