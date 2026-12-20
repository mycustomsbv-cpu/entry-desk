# Entry Desk on Supabase + Vercel: files and upload steps

Entry Desk reads live data from Supabase. The tariff schedule is checked against
USITC every day, and Federal Register notices are synced every hour. (CBP CSMS has no public list any more, so it is linked, not synced; see the note in sync-notices/index.ts.)
Only official US government sources are used.

Nothing here has been deployed. Do the steps below once management approves.

## What is in this folder

| File | Goes to | What it does |
| --- | --- | --- |
| `supabase/migrations/001_schema.sql` | Supabase SQL Editor (run 1st) | Creates 12 tables, Row Level Security and the read functions the page calls |
| `supabase/migrations/002_seed.sql` | Supabase SQL Editor (run 2nd) | Loads CBP fees FY2026 and FY2027, the Chapter 99 remedy matrix, reference lists and the curated changelog |
| `supabase/functions/sync-notices/index.ts` | Supabase Edge Functions | Hourly job: Federal Register API into `notices` (CBP CSMS optional, off by default) |
| `supabase/migrations/003_schedule.sql` | Supabase SQL Editor (run 3rd, after the function exists) | Schedules the hourly job with pg_cron. The secret key is kept in Vault |
| `supabase/config.toml` | Repository | Turns off JWT checking for the function (it checks the key itself) |
| `sync/sync_hts.py` | Repository, run by GitHub Actions | Daily USITC check. Does a full sync only when USITC changed |
| `.github/workflows/sync-hts.yml` | Repository | Runs `sync_hts.py` every day at 06:00 UTC (11:30 India time) |
| `site/index.html` | Vercel | The Entry Desk page, now loading from Supabase |
| `site/img/` | Vercel | Background photos (Capitol + flag, waving flag) and the Blackstone Shipping logo |
| `site/fonts/` | Vercel | Self-hosted fonts (open licence) |
| `site/config.js` | Vercel | Supabase URL and **publishable** key. Edit before deploying |
| `api/hts-check.js` | Vercel | `/api/hts-check?hts=6109.10.00` compares one line with USITC live |
| `vercel.json` | Vercel | Serves `site/`, adds security headers |

## Step 1: Supabase project

1. Create a project at supabase.com (company account; Pro plan for production).
2. **SQL Editor > New query**: paste `001_schema.sql`, click **Run**.
3. New query: paste `002_seed.sql`, click **Run**.
4. **Project Settings > API Keys**: create a publishable key and a secret key if
   none exist. Copy both. The secret key (`sb_secret_...`) is never put in the page.

## Step 2: Load the tariff schedule (first time)

On any PC with Python 3.10+ (no packages needed):

```
set SUPABASE_URL=https://<project-ref>.supabase.co        (Windows)
set SUPABASE_SECRET_KEY=sb_secret_...
python sync/sync_hts.py --force
```

This downloads all 99 chapters from USITC (about 2 to 5 minutes) and makes them live.
macOS/Linux: use `export` instead of `set`.

Fallback if USITC cannot be reached: `python sync/sync_hts.py --from-hts-data-js site/hts-data.js`
loads the old August 2026 file. The next daily run replaces it.

## Step 3: Hourly notices job

1. Install the Supabase CLI, then in this folder:
   ```
   supabase login
   supabase link --project-ref <project-ref>
   supabase functions deploy sync-notices --no-verify-jwt
   ```
   (Or Dashboard > Edge Functions > Deploy a new function > name `sync-notices`,
   paste `index.ts`, and switch **Verify JWT** off.)
2. Open `003_schedule.sql`, replace `<PROJECT_REF>` and `<SECRET_KEY>`, run it in
   the SQL Editor, then close it **without saving** the key anywhere.
3. After an hour, check: `select * from sync_runs order by started_at desc;`

## Step 4: GitHub repository and daily HTS job

1. Create a **private** repository and upload this whole folder.
2. **Settings > Secrets and variables > Actions > New repository secret**:
   `SUPABASE_URL` and `SUPABASE_SECRET_KEY`.
3. **Actions > Sync HTS from USITC to Supabase > Run workflow** to test it once.

## Step 5: Vercel (after management approval)

1. Edit `site/config.js`: put in the project URL and the **publishable** key. Commit.
2. Vercel > **Add New > Project** > import the repository.
   Framework preset: **Other**. Leave the build command empty. `vercel.json` sets
   the output folder to `site`.
3. Deploy. Test `https://<your-app>.vercel.app/` and
   `https://<your-app>.vercel.app/api/hts-check?hts=6109.10.00`.
4. Add the company domain under **Settings > Domains**.
5. Staff-only? Turn on **Settings > Deployment Protection**.

## Keeping it correct (data owner)

- **Review queue**: notices that mention Chapter 99, Section 122/201/232/301/338
  or CBP user fees land in `review_queue`. Open it in **Table Editor**, enter any
  rate change in `remedy_rates` / `remedy_programs` / `fee_schedules` with the
  notice citation, then set the queue row's `status` to `entered` or `not_relevant`.
- **Every edit is logged** in `change_log` (who, when, old and new row).
- **New fiscal year fees**: add a `fee_schedules` row when CBP publishes the
  annual CBP Decision (usually late July, effective 1 October). The page warns
  when an entry date has no fee schedule.
- **Before go-live, re-check the remedy rows.** They were curated on 2026-07-25.
  In particular, `sec338_canada` still says `PENDING` for 2026-08-19; confirm the
  current status from the Federal Register and CSMS and update it.

## Security, in short

- The page holds only the publishable key. Row Level Security lets it **read**
  public tariff tables and nothing else. It cannot write anything, and it cannot
  see `review_queue`, `sync_runs` or `change_log`.
- The secret key lives only in GitHub Actions secrets and Supabase Vault.
- No customer, shipment or personal data is stored.

## What changed in index.html

- New look (executive style): dark landing page with a live example card, real data figures, fee calculator, notices digest, an executive/technical overview and a status light in the footer, followed by the full calculator. Every number on the page comes from the database; nothing is invented. Your US flag and Capitol photos are in `site/img/`. Fonts are bundled in `site/fonts/` (Instrument Serif, Inter, JetBrains Mono; SIL Open Font License), so the page makes no calls to font services. The page talks only to Supabase and its own `/api/hts-check`.

- Loads data from Supabase (`hub_bundle`, `hub_lines`) instead of `hts-data.js`;
  the 30,000 tariff lines are cached in the browser until USITC publishes a new revision.
- CBP fees are chosen by **date of entry** (FY2026 before 2026-10-01, FY2027 after).
- Section 301 forced-labor rates are chosen by date of entry.
- Section 122 (2026-02-24 to 2026-07-24) and IEEPA (2025-02-04 to 2026-02-24)
  are flagged for back-dated entries, not silently ignored.
- "Refresh live updates" re-reads the database, which the hourly job keeps current.
- The age dial shows the last day USITC was confirmed unchanged.
