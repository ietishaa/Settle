{{ config(severity = 'warn') }}
-- Data-quality signal (expected to warn on dirty data): invoices paid more than once.
select invoice_id, count(*) as n_payments, sum(amount) as total_paid
from {{ ref('stg_accounting_ledger__ap_payments') }}
group by invoice_id
having count(*) > 1
