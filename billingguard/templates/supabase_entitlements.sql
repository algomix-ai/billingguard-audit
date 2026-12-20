-- Read-only export for BillingGuard. Never export email, name, or phone.
-- Keep this query limited to the four allowlisted entitlement fields.
select
  customer_id,
  status,
  plan_key,
  seats
from public.entitlements
order by customer_id;
