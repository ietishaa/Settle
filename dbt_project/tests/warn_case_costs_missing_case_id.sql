{{ config(severity = 'warn') }}
-- Data-quality signal (expected to warn on dirty data): case-cost invoices with no case_id.
select i.invoice_id, i.vendor_id, i.amount
from {{ ref('stg_accounting_ledger__ap_invoices') }} i
join {{ ref('stg_accounting_ledger__vendors') }} v using (vendor_id)
where v.default_account_id = '1200' and i.case_id is null
