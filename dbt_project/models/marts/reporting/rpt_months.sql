-- Reporting periods: every month from the first to the last GL entry date.
select
    period,
    min(date_day) as month_start,
    max(date_day) as month_end,
    count(*) as days_in_month
from {{ ref('dim_date') }}
where date_day between (select cast(date_trunc('month', min(entry_date)) as date) from {{ ref('fct_gl') }})
                   and (select max(month_end) from {{ ref('dim_date') }}
                        where date_day = (select max(entry_date) from {{ ref('fct_gl') }}))
group by period
