-- Read-only, PII-free BillingGuard export for a generic PostgreSQL SaaS schema.
select
  customer_id,
  status,
  plan_key,
  seats
from entitlements
order by customer_id;
