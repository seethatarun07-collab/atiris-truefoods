-- Run once in the Supabase SQL Editor for Atiris Customer Connect.
create table if not exists public.consultations (
  id text primary key,
  data jsonb not null default '{}'::jsonb
);

-- Only the Flask backend should access this table. The backend uses the Supabase
-- service-role client; never place a service-role key in browser JavaScript.
alter table public.consultations enable row level security;
revoke all on table public.consultations from anon, authenticated;
grant all on table public.consultations to service_role;
