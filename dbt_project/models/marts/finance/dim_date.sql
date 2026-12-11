-- Calendar spine covering pre-migration case history through the forecast horizon.
with days as (
    select cast(d as date) as date_day
    from generate_series(cast('2020-01-01' as date), cast('2028-12-31' as date), interval 1 day) as t(d)
)
select
    date_day,
    extract(year from date_day) as year,
    extract(quarter from date_day) as quarter,
    extract(month from date_day) as month,
    strftime(date_day, '%Y-%m') as period,
    cast(date_trunc('month', date_day) as date) as month_start,
    cast(date_trunc('month', date_day) + interval 1 month - interval 1 day as date) as month_end,
    cast(date_trunc('week', date_day) as date) as week_start,
    extract(isodow from date_day) as iso_day_of_week,
    extract(isodow from date_day) >= 6 as is_weekend,
    extract(isodow from date_day) < 6 as is_business_day,
    date_day = cast(date_trunc('month', date_day) + interval 1 month - interval 1 day as date) as is_month_end
from days
