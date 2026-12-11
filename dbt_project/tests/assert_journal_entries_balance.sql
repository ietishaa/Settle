-- Every journal entry must balance (debits = credits).
select journal_id, sum(debit) as debits, sum(credit) as credits
from {{ ref('fct_gl') }}
group by journal_id
having sum(debit) <> sum(credit)
