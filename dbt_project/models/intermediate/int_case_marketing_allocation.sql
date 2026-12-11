-- Lead-gen spend is billed per tort per day; spread it evenly over that day's intakes.
with spend as (
    select l.tort_id, e.entry_date, sum(l.net_debit) as marketing_spend
    from {{ ref('stg_accounting_ledger__journal_lines') }} l
    join {{ ref('stg_accounting_ledger__journal_entries') }} e using (journal_id)
    where l.account_id = '5200' and e.source = 'AP' and l.tort_id is not null
    group by 1, 2
),
intakes as (
    select case_id, tort_id, intake_date,
           count(*) over (partition by tort_id, intake_date) as leads_that_day
    from {{ ref('stg_case_management__cases') }}
    where intake_date >= cast('{{ var("sim_start") }}' as date)
)
select
    i.case_id,
    cast(s.marketing_spend / i.leads_that_day as decimal(18, 2)) as marketing_cost_allocated
from intakes i
join spend s on s.tort_id = i.tort_id and s.entry_date = i.intake_date
