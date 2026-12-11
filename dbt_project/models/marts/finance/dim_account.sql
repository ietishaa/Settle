-- Chart of accounts with financial-statement mapping.
with accounts as (select * from {{ ref('stg_accounting_ledger__accounts') }})
select
    account_id,
    account_name,
    account_type,
    normal_balance,
    case when account_type in ('asset', 'liability', 'equity') then 'balance_sheet' else 'income_statement' end as statement,
    case
        when account_id = '4000' then 'Revenue'
        when account_id = '4100' then 'Other income'
        when account_id in ('5000', '5100') then 'Direct case costs'
        when account_id = '5200' then 'Marketing & lead generation'
        when account_id between '6000' and '6999' then 'Operating expenses'
        when account_id = '7000' then 'Interest expense'
        when account_id in ('1000', '1010', '1100', '1200', '1300') then 'Current assets'
        when account_id in ('1500', '1510') then 'Fixed assets'
        when account_id in ('2000', '2100', '2200', '2300', '2400') then 'Current liabilities'
        when account_id = '2500' then 'Long-term liabilities'
        else 'Equity'
    end as report_section,
    case
        when account_id in ('1000', '1010') then 'cash'
        when account_id = '1510' then 'operating_noncash'
        when account_id in ('1500') then 'investing'
        when account_id in ('2500', '3000', '3100', '3200') then 'financing'
        when account_type in ('asset', 'liability') then 'operating_working_capital'
        else 'net_income'
    end as cash_flow_section,
    -- multiply net_debit by this to present an account in its natural sign
    case when account_type in ('asset', 'expense') then 1 else -1 end as natural_sign
from accounts
