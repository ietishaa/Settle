-- Bank transactions (operating + IOLTA trust) with a cash category and running balance.
with txns as (
    select t.*, a.account_type as bank_account_type, a.gl_account_id, a.opening_balance
    from {{ ref('stg_bank_feed__transactions') }} t
    join {{ ref('stg_bank_feed__accounts') }} a using (bank_account_id)
)
select
    bank_txn_id,
    bank_account_id,
    bank_account_type,
    gl_account_id,
    posted_date,
    amount,
    case when amount >= 0 then 'inflow' else 'outflow' end as direction,
    txn_type,
    description,
    counterparty,
    reference,
    case
        when description like '%MISDIRECTED%' or counterparty in ('UNKNOWN QSF ADMINISTRATOR', 'UNIDENTIFIED') then 'unidentified'
        when description like 'WIRE IN %SETTLEMENT QSF%' then 'settlement_receipt'
        when txn_type = 'BOOK_TRANSFER' then 'trust_transfer'
        when description = 'CLIENT SETTLEMENT DISBURSEMENT' then 'client_disbursement'
        when description like '%REFERRAL FEE%' then 'referral_fee'
        when description like '%PAYROLL%' then 'payroll'
        when description like '%FACILITY ADVANCE%' then 'funding_draw'
        when description like '%FACILITY PAYDOWN%' then 'funding_repayment'
        when description like '%FACILITY INTEREST%' then 'funding_interest'
        when description = 'PARTNER DISTRIBUTION' then 'partner_distribution'
        when txn_type = 'FEE' then 'bank_fee'
        when txn_type in ('ACH_DEBIT', 'CHECK') then 'vendor_payment'
        else 'other'
    end as cash_category,
    opening_balance + sum(amount) over (
        partition by bank_account_id order by posted_date, bank_txn_id
        rows between unbounded preceding and current row
    ) as running_balance
from txns
