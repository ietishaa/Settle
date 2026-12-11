{#- Keep the most recently landed version of each key (late/replayed rows supersede earlier ones). -#}
{% macro latest_record(relation, key, columns) -%}
select {{ columns | join(', ') }}
from (
    select *, row_number() over (partition by {{ key }} order by _landing_date desc, _ingested_at desc) as _rn
    from {{ relation }}
) ranked
where _rn = 1
{%- endmacro %}
