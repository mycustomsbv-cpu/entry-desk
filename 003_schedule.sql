-- =============================================================================
-- Entry Desk: hourly notices sync. Run THIRD, after the sync-notices Edge
-- Function is deployed.
--
-- BEFORE RUNNING: put the secret key into Vault using the dashboard form
--   Project Settings > Vault > Add new secret
--     Name:  entry_desk_secret_key
--     Value: your sb_secret_... key (Project Settings > API Keys)
-- Nothing in this file needs editing; the project URL is already filled in.
--
-- The key is stored encrypted in Supabase Vault, not in the cron job text.
-- =============================================================================

create extension if not exists pg_cron;
create extension if not exists pg_net;

-- Store (or replace) the two values in Vault.
do $$
begin
  if exists (select 1 from vault.secrets where name = 'entry_desk_project_url') then
    perform vault.update_secret((select id from vault.secrets where name = 'entry_desk_project_url'),
                                'https://bwpmvdhvwgshvazlkbce.supabase.co');
  else
    perform vault.create_secret('https://bwpmvdhvwgshvazlkbce.supabase.co', 'entry_desk_project_url');
  end if;
  if not exists (select 1 from vault.secrets where name = 'entry_desk_secret_key') then
    raise exception 'Add the Vault secret entry_desk_secret_key first (Project Settings > Vault > Add new secret)';
  end if;
end $$;

-- Every hour at minute 15. Re-running this replaces the job of the same name.
select cron.schedule(
  'entry-desk-sync-notices',
  '15 * * * *',
  $$
  select net.http_post(
    url     := (select decrypted_secret from vault.decrypted_secrets where name = 'entry_desk_project_url')
               || '/functions/v1/sync-notices',
    headers := jsonb_build_object(
                 'Content-Type', 'application/json',
                 'apikey', (select decrypted_secret from vault.decrypted_secrets where name = 'entry_desk_secret_key')),
    body    := '{}'::jsonb,
    timeout_milliseconds := 120000
  );
  $$
);

-- Keep the job log small: delete sync_runs older than 90 days, daily at 03:30 UTC.
select cron.schedule(
  'entry-desk-prune-sync-runs',
  '30 3 * * *',
  $$ delete from public.sync_runs where started_at < now() - interval '90 days' $$
);

-- Check: select * from cron.job;  and after an hour:
--        select * from public.sync_runs order by started_at desc limit 10;
