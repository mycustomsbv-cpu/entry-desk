-- =============================================================================
-- Entry Desk (US Customs Hub) on Supabase: schema, security and read functions
-- Run this FIRST, in Supabase Dashboard > SQL Editor > New query > Run.
-- Safe to re-run: every object is created with IF NOT EXISTS / OR REPLACE.
--
-- Data sources (official US government only):
--   USITC HTS REST exportList  -> hts_snapshots, hts_lines, chapter_hashes
--   Federal Register API       -> notices
--   CBP CSMS (CBP GovDelivery)  -> notices
--   Remedy rates and CBP fees are entered by the data owner from Federal
--   Register / CSMS notices, each row citing its notice.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. Tariff schedule (USITC)
-- ---------------------------------------------------------------------------
create table if not exists public.hts_snapshots (
  id              bigint generated always as identity primary key,
  revision_label  text        not null,
  source          text        not null default 'USITC HTS REST exportList',
  fetched_at      timestamptz not null default now(),
  line_count      integer     not null default 0,
  status          text        not null default 'loading'
                  check (status in ('loading','validated','live','retired','failed')),
  is_current      boolean     not null default false,
  notes           text
);
-- Exactly one snapshot can be current at a time.
create unique index if not exists hts_snapshots_one_current
  on public.hts_snapshots (is_current) where is_current;

create table if not exists public.hts_lines (
  snapshot_id   bigint  not null references public.hts_snapshots(id) on delete cascade,
  htsno         text    not null,
  chapter       text    not null,
  indent        integer,
  description   text    not null,
  units         text,
  general       text,      -- raw cell as published by USITC
  special       text,
  other         text,      -- column 2
  footnotes     text,
  quota_qty     text,
  additional    text,
  rate_general  text,      -- general rate after walking up to the parent line
  rate_special  text,      -- special rate after walking up to the parent line
  primary key (snapshot_id, htsno)
);
create index if not exists hts_lines_chapter on public.hts_lines (snapshot_id, chapter);
create index if not exists hts_lines_fts
  on public.hts_lines using gin (to_tsvector('english', description));

create table if not exists public.chapter_hashes (
  snapshot_id bigint not null references public.hts_snapshots(id) on delete cascade,
  chapter     text   not null,
  sha1        text   not null,
  lines       integer,
  primary key (snapshot_id, chapter)
);

-- ---------------------------------------------------------------------------
-- 2. Chapter 99 trade remedies (data owner maintains, from official notices)
-- ---------------------------------------------------------------------------
create table if not exists public.remedy_programs (
  id              text primary key,              -- e.g. sec301_forced_labor
  kind            text not null,                 -- sec301_fl, sec301_china, sec232, sec338, sec122, ieepa, advisory
  name            text not null,
  status          text not null,
  effective_from  date,
  effective_to    date,                          -- null = still in force
  ch99_range      text,
  us_note         text,
  legal_cite      text,                          -- FR citation / proclamation / CSMS number
  source_url      text,                          -- link to the official notice
  note            text,
  detail          jsonb not null default '{}'::jsonb,  -- program-specific extras (232 families, 338 headings, rate lists)
  sort            integer not null default 100,
  updated_at      timestamptz not null default now()
);

create table if not exists public.remedy_rates (
  id                bigint generated always as identity primary key,
  program_id        text not null references public.remedy_programs(id) on delete cascade,
  origin            text not null,               -- ISO-2 country code, or EU
  ch99              text not null,
  ch99_below        text,                        -- combined-rate economies only
  ch99_at_or_above  text,
  rate              numeric(8,5) not null,       -- 0.125 = 12.5%
  mode              text not null check (mode in ('additive','combined')),
  effective_from    date not null,
  effective_to      date,
  legal_cite        text,
  updated_at        timestamptz not null default now(),
  unique (program_id, origin, effective_from)
);

create table if not exists public.remedy_exemptions (
  program_id   text not null references public.remedy_programs(id) on delete cascade,
  ch99         text not null,
  description  text not null,
  primary key (program_id, ch99)
);

-- ---------------------------------------------------------------------------
-- 3. CBP user fees, one row per fiscal year (dated, so back-dated entries work)
-- ---------------------------------------------------------------------------
create table if not exists public.fee_schedules (
  fiscal_year     text primary key,              -- 'FY2027'
  effective_from  date not null,
  effective_to    date not null,
  mpf_rate        numeric(8,6) not null,         -- 0.003464 = 0.3464%
  mpf_min         numeric(10,2) not null,
  mpf_max         numeric(10,2) not null,
  mpf_manual      numeric(10,2) not null,        -- manual entry surcharge
  mpf_informal    numeric(10,2) not null,        -- informal, automated
  hmf_rate        numeric(8,6) not null,         -- 0.00125 = 0.125%
  legal_cite      text not null,
  source_url      text,
  updated_at      timestamptz not null default now(),
  check (effective_to >= effective_from)
);

-- ---------------------------------------------------------------------------
-- 4. Reference lists (program codes, country names, EU members, keywords ...)
-- ---------------------------------------------------------------------------
create table if not exists public.reference_lists (
  list_name  text not null,
  code       text not null,
  value      jsonb not null,
  shape      text not null check (shape in ('map','list')),
  sort       integer not null default 0,
  primary key (list_name, code)
);

-- ---------------------------------------------------------------------------
-- 5. Notices feed (Federal Register + CBP CSMS) and the review queue
-- ---------------------------------------------------------------------------
create table if not exists public.notices (
  id            bigint generated always as identity primary key,
  source        text not null check (source in ('federal_register','cbp_csms','curated')),
  doc_key       text not null,                   -- FR document number, CSMS number, or curated key
  published_on  date,
  first_seen    timestamptz not null default now(),
  type          text,
  citation      text,
  agency        text,
  title         text not null,
  abstract      text,
  url           text,
  unique (source, doc_key)
);
create index if not exists notices_date on public.notices (published_on desc nulls last, first_seen desc);

create table if not exists public.review_queue (
  id          bigint generated always as identity primary key,
  notice_id   bigint not null unique references public.notices(id) on delete cascade,
  reason      text not null,
  status      text not null default 'open' check (status in ('open','entered','not_relevant')),
  created_at  timestamptz not null default now(),
  handled_by  text,
  handled_at  timestamptz,
  comment     text
);

-- ---------------------------------------------------------------------------
-- 6. Job log and change log
-- ---------------------------------------------------------------------------
create table if not exists public.sync_runs (
  id            bigint generated always as identity primary key,
  job           text not null check (job in ('hts','notices')),
  started_at    timestamptz not null default now(),
  finished_at   timestamptz,
  status        text not null default 'running'
                check (status in ('running','ok','no_change','failed')),
  rows_changed  integer,
  detail        text
);
create index if not exists sync_runs_job on public.sync_runs (job, started_at desc);

create table if not exists public.change_log (
  id          bigint generated always as identity primary key,
  table_name  text not null,
  row_key     text,
  action      text not null,
  old_row     jsonb,
  new_row     jsonb,
  changed_by  text not null default current_user,
  changed_at  timestamptz not null default now()
);

-- Every edit to remedies, fees and reference lists is logged with who and when.
create or replace function public.log_change() returns trigger
language plpgsql security definer set search_path = public as $$
declare
  claims jsonb := nullif(current_setting('request.jwt.claims', true), '')::jsonb;
  who    text  := coalesce(claims->>'email', claims->>'role', current_user);
begin
  insert into public.change_log(table_name, row_key, action, old_row, new_row, changed_by)
  values (tg_table_name,
          coalesce(to_jsonb(new)->>'id', to_jsonb(old)->>'id',
                   to_jsonb(new)->>'fiscal_year', to_jsonb(old)->>'fiscal_year',
                   concat_ws(':', to_jsonb(coalesce(new, old))->>'list_name',
                                  to_jsonb(coalesce(new, old))->>'code')),
          tg_op,
          case when tg_op <> 'INSERT' then to_jsonb(old) end,
          case when tg_op <> 'DELETE' then to_jsonb(new) end,
          who);
  return coalesce(new, old);
end $$;

do $$
declare t text;
begin
  foreach t in array array['remedy_programs','remedy_rates','remedy_exemptions',
                           'fee_schedules','reference_lists']
  loop
    execute format('drop trigger if exists %I_log on public.%I', t, t);
    execute format('create trigger %I_log after insert or update or delete on public.%I
                    for each row execute function public.log_change()', t, t);
  end loop;
end $$;

-- New notices that mention a remedy or fee change go to the review queue.
create or replace function public.flag_notice_for_review() returns trigger
language plpgsql security definer set search_path = public as $$
declare
  txt    text := lower(coalesce(new.title,'') || ' ' || coalesce(new.abstract,''));
  reason text;
begin
  if new.source = 'curated' then return new; end if;
  reason := case
    when txt ~ 'user fee|merchandise processing fee|harbor maintenance' then 'CBP fee change'
    when txt ~ '9903\.' then 'Chapter 99 heading mentioned'
    when txt ~ 'section\s*(122|201|232|301|338)' then 'Section 122/201/232/301/338 action'
    when txt ~ 'reciprocal|ieepa|surcharge|tariff rate|additional dut' then 'Possible new duty'
    else null end;
  if reason is not null then
    insert into public.review_queue(notice_id, reason) values (new.id, reason)
    on conflict (notice_id) do nothing;
  end if;
  return new;
end $$;

drop trigger if exists notices_flag on public.notices;
create trigger notices_flag after insert on public.notices
  for each row execute function public.flag_notice_for_review();

-- ---------------------------------------------------------------------------
-- 7. Row Level Security
--    Browser (publishable key, roles anon/authenticated): READ public tariff data only.
--    Sync jobs use the secret key (service_role), which bypasses RLS.
--    Data owner edits in the Supabase dashboard (Table Editor).
-- ---------------------------------------------------------------------------
do $$
declare t text;
begin
  foreach t in array array['hts_snapshots','hts_lines','chapter_hashes','remedy_programs',
                           'remedy_rates','remedy_exemptions','fee_schedules',
                           'reference_lists','notices','review_queue','sync_runs','change_log']
  loop
    execute format('alter table public.%I enable row level security', t);
    -- belt and braces: the browser roles can never write, whatever the policies say
    execute format('revoke insert, update, delete, truncate on public.%I from anon, authenticated', t);
  end loop;

  foreach t in array array['hts_snapshots','hts_lines','chapter_hashes','remedy_programs',
                           'remedy_rates','remedy_exemptions','fee_schedules',
                           'reference_lists','notices']
  loop
    execute format('drop policy if exists %I on public.%I', 'public read', t);
    execute format('create policy %I on public.%I for select to anon, authenticated using (true)',
                   'public read', t);
    execute format('grant select on public.%I to anon, authenticated', t);
  end loop;
end $$;
-- review_queue, sync_runs and change_log have NO policy and no grant: invisible to the browser.
revoke all on public.review_queue, public.sync_runs, public.change_log from anon, authenticated;
-- The sync jobs (secret key = service_role) need full access. Supabase grants this by default; stated here to be explicit.
grant all on all tables in schema public to service_role;
grant usage, select on all sequences in schema public to service_role;

-- ---------------------------------------------------------------------------
-- 8. Snapshot promotion (called by the HTS sync job with the secret key)
-- ---------------------------------------------------------------------------
drop function if exists public.promote_snapshot(bigint);
create or replace function public.promote_snapshot(p_id bigint, p_allow_big_change boolean default false)
returns jsonb language plpgsql security definer set search_path = public as $$
declare
  new_count   integer;
  old_count   integer;
  chapters    integer;
  ch99        integer;
begin
  select count(*), count(distinct chapter), count(*) filter (where chapter = '99')
    into new_count, chapters, ch99
    from hts_lines where snapshot_id = p_id;
  select line_count into old_count from hts_snapshots where is_current;

  if chapters < 97 then
    raise exception 'Snapshot % has only % chapters (expected 98: 01-99 without reserved 77)', p_id, chapters;
  end if;
  if ch99 = 0 then
    raise exception 'Snapshot % has no chapter 99 lines', p_id;
  end if;
  if not p_allow_big_change and old_count is not null and abs(new_count - old_count) > old_count * 0.02 then
    raise exception 'Snapshot % has % lines vs % in the live one (more than 2%% change); check before promoting',
      p_id, new_count, old_count;
  end if;

  update hts_snapshots set is_current = false, status = 'retired' where is_current;
  update hts_snapshots set is_current = true, status = 'live', line_count = new_count where id = p_id;
  return jsonb_build_object('promoted', p_id, 'lines', new_count, 'chapters', chapters);
end $$;
revoke execute on function public.promote_snapshot(bigint, boolean) from public, anon, authenticated;
grant  execute on function public.promote_snapshot(bigint, boolean) to service_role;

-- ---------------------------------------------------------------------------
-- 9. Read functions used by index.html
-- ---------------------------------------------------------------------------

-- All tariff lines of the current snapshot, as the compact arrays the page's
-- engine already uses: [hts, description, general, special, column2, units].
create or replace function public.hub_lines(p_snapshot bigint default null)
returns jsonb language sql stable security invoker set search_path = public as $$
  select coalesce(jsonb_agg(jsonb_build_array(
           l.htsno, l.description,
           coalesce(l.rate_general, l.general, ''), coalesce(l.rate_special, l.special, ''),
           coalesce(l.other, ''), coalesce(l.units, ''))
         order by l.htsno), '[]'::jsonb)
  from hts_lines l
  where l.snapshot_id = coalesce(p_snapshot, (select id from hts_snapshots where is_current));
$$;

-- Everything else the page needs, in one call, shaped like the old HUB object.
-- SECURITY DEFINER only so it can read job timestamps from sync_runs; it
-- returns public tariff data and nothing else.
create or replace function public.hub_bundle()
returns jsonb language plpgsql stable security definer set search_path = public as $$
declare
  snap        hts_snapshots;
  hts_ok      timestamptz;
  notices_ok  timestamptz;
  fee_now     jsonb;
  fees_all    jsonb;
  fl          remedy_programs;
  s338        remedy_programs;
  s232        remedy_programs;
  result      jsonb;
begin
  select * into snap from hts_snapshots where is_current;
  select max(finished_at) into hts_ok from sync_runs where job = 'hts' and status in ('ok','no_change');
  select max(finished_at) into notices_ok from sync_runs where job = 'notices' and status = 'ok';

  select coalesce(jsonb_agg(jsonb_build_object(
           'label', fiscal_year, 'cite', legal_cite, 'url', source_url,
           'from', effective_from, 'expires', effective_to,
           'mpfRate', mpf_rate, 'mpfMin', mpf_min, 'mpfMax', mpf_max,
           'mpfManual', mpf_manual, 'mpfInformal', mpf_informal, 'hmfRate', hmf_rate)
         order by effective_from), '[]'::jsonb)
    into fees_all from fee_schedules;
  select f into fee_now from jsonb_array_elements(fees_all) f
   where (f->>'from')::date <= current_date and (f->>'expires')::date >= current_date limit 1;
  if fee_now is null then  -- no schedule covers today: use the latest and let the page warn
    fee_now := fees_all -> (jsonb_array_length(fees_all) - 1);
  end if;

  select * into fl   from remedy_programs where id = 'sec301_forced_labor';
  select * into s338 from remedy_programs where id = 'sec338_canada';
  select * into s232 from remedy_programs where id = 'sec232';

  result := jsonb_build_object(
    'meta', jsonb_build_object(
      'snapshotId',    snap.id,
      'revision',      snap.revision_label,
      'fetched',       greatest(snap.fetched_at, hts_ok),     -- last time USITC was confirmed unchanged
      'snapshotFetched', snap.fetched_at,
      'exported',      notices_ok,                            -- null until the notices job has run
      'loadedAt',      now(),
      'lines',         snap.line_count,
      'appVersion',    '10.0-supabase',
      'curatedAsOf',   (select max(updated_at)::date from remedy_programs),
      'updatesLive',   coalesce(notices_ok > now() - interval '3 hours', false),
      'updatesNewest', (select max(published_on) from notices where published_on <= current_date),
      'canary',        coalesce((select jsonb_object_agg(chapter, jsonb_build_object('sha1', sha1, 'lines', lines))
                                   from chapter_hashes where snapshot_id = snap.id), '{}'::jsonb),
      'fees',          fee_now),
    'feeSchedules', fees_all,
    'remedies', jsonb_build_object(
      'forcedLabor', jsonb_build_object(
        'effectiveFrom', fl.effective_from,
        'effectiveTo',   fl.effective_to,
        'ch99Range',     fl.ch99_range,
        'note',          fl.note,
        -- rates in force today (used for lists and the origin picker)
        'countries', coalesce((select jsonb_object_agg(origin, jsonb_strip_nulls(jsonb_build_object(
                         'ch99', ch99, 'rate', rate, 'mode', mode,
                         'ch99_below', ch99_below, 'ch99_at_or_above', ch99_at_or_above)))
                       from remedy_rates
                      where program_id = 'sec301_forced_labor'
                        and effective_from <= current_date
                        and (effective_to is null or effective_to >= current_date)), '{}'::jsonb),
        -- every dated rate, so the page can price back-dated entries
        'rates', coalesce((select jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
                         'origin', origin, 'ch99', ch99, 'rate', rate, 'mode', mode,
                         'ch99_below', ch99_below, 'ch99_at_or_above', ch99_at_or_above,
                         'from', effective_from, 'to', effective_to)) order by origin, effective_from)
                       from remedy_rates where program_id = 'sec301_forced_labor'), '[]'::jsonb),
        'exemptions', coalesce((select jsonb_object_agg(ch99, description)
                         from remedy_exemptions where program_id = 'sec301_forced_labor'), '{}'::jsonb)),
      'sec338', jsonb_build_object(
        'effectiveFrom', s338.effective_from,
        'effectiveTo',   s338.effective_to,
        'rate',          s338.detail->'rate',
        'headings',      coalesce(s338.detail->'headings', '{}'::jsonb),
        'note',          s338.note),
      'sec232', coalesce(s232.detail->'families', '[]'::jsonb),
      'programs', coalesce((select jsonb_agg(
                     (p.detail - 'families' - 'headings')
                     || jsonb_strip_nulls(jsonb_build_object(
                          'id', p.id, 'name', p.name, 'kind', p.kind, 'status', p.status,
                          'effective_from', p.effective_from, 'effective_to', p.effective_to,
                          'ch99_range', p.ch99_range, 'us_note', p.us_note,
                          'legal_cite', p.legal_cite, 'source_url', p.source_url, 'note', p.note))
                     order by p.sort, p.id) from remedy_programs p), '[]'::jsonb),
      'sequence', coalesce((select jsonb_agg(value order by sort)
                     from reference_lists where list_name = 'sequence'), '[]'::jsonb)),
    'ref', coalesce((
        select jsonb_object_agg(list_name, v) from (
          select list_name,
                 case when min(shape) = 'map' then jsonb_object_agg(code, value)
                      else jsonb_agg(value order by sort) end as v
            from reference_lists where list_name <> 'sequence'
           group by list_name) x), '{}'::jsonb),
    'updates', coalesce((
        select jsonb_agg(u order by u_upcoming desc, u_date desc nulls last) from (
          -- programs that start in the future, computed fresh on every call
          select jsonb_build_object('date', p.effective_from, 'type', 'UPCOMING',
                   'citation', p.id, 'agency', 'Remedy table',
                   'title', p.name || ' -- takes effect in ' || (p.effective_from - current_date) || ' days',
                   'abstract', p.note, 'url', p.source_url) as u,
                 true as u_upcoming, p.effective_from as u_date
            from remedy_programs p where p.effective_from > current_date
          union all
          select * from (
            select jsonb_strip_nulls(jsonb_build_object(
                     'date', n.published_on, 'type', n.type, 'citation', n.citation,
                     'agency', n.agency, 'title', n.title, 'abstract', n.abstract, 'url', n.url,
                     'source', n.source, 'isLive', n.source <> 'curated')),
                   false, coalesce(n.published_on, n.first_seen::date)
              from notices n
             order by coalesce(n.published_on, n.first_seen::date) desc nulls last
             limit 150) recent
        ) q), '[]'::jsonb)
  );
  return result;
end $$;

grant execute on function public.hub_lines(bigint) to anon, authenticated;
grant execute on function public.hub_bundle()      to anon, authenticated;

-- Tell the API layer to pick up the changes now.
notify pgrst, 'reload schema';
