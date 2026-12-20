-- Restore customer-only read access to payment history.
-- Payment writes remain server-only; this policy exposes only the caller's rows.
create policy payments_select_own
on public.payments
for select
to authenticated
using ((select auth.uid()) = user_id);
