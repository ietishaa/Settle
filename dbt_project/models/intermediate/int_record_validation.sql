-- Record-level validation rules feeding the "% records passing validation" KPI.
-- Phase 3 controls write the authoritative results to audit.check_results.
{% set max_lag = var('validation_max_lag_days') %}
{# records from the initial historical load are migrated history, not late data #}
{% set initial_load = "cast('" ~ var('sim_start') ~ "' as date)" %}
with invoices as (
    select
        'ap_invoice' as record_type, i.invoice_id as record_id, i.invoice_date as business_date,
        (v.default_account_id = '1200' and i.case_id is null) as fail_missing_case_id,
        (i.account_id <> v.default_account_id) as fail_account_coding,
        (i.landing_lag_days > {{ max_lag }} and i.landed_date > {{ initial_load }}) as fail_late_arrival,
        false as fail_duplicate_payment
    from {{ ref('stg_accounting_ledger__ap_invoices') }} i
    join {{ ref('stg_accounting_ledger__vendors') }} v using (vendor_id)
),
payments as (
    select
        'ap_payment', payment_id, payment_date, false, false, false,
        row_number() over (partition by invoice_id order by payment_date, payment_id) > 1
    from {{ ref('stg_accounting_ledger__ap_payments') }}
),
stage_events as (
    select 'case_stage_event', event_id, event_date, false, false,
           landing_lag_days > {{ max_lag }} and landed_date > {{ initial_load }}, false
    from {{ ref('stg_case_management__case_stage_events') }}
),
unioned as (
    select * from invoices
    union all select * from payments
    union all select * from stage_events
)
select
    *,
    not (fail_missing_case_id or fail_account_coding or fail_late_arrival or fail_duplicate_payment) as passed
from unioned
