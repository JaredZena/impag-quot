# Audit log, error log and session replay ("Actividad")

Asked 2026-12-11 by Jared: record everyone who changes things in the admin
(Hernán first), be able to replay their sessions, and above all see the errors
they run into so they can be fixed later.

## Decisions (defaults taken, change any of them later)

- **Self-hosted replay** with rrweb 2.4 (open source). Recordings go to the
  private R2 bucket (`replays/…`), never to Neon (Neon's quota took prod down on
  09-28). No new vendor or account. PostHog/Sentry were the alternative: free
  tiers, but customer phones and costs would sit on a third party.
- **Who can see it**: `AUDIT_VIEWER_EMAILS` (App Runner env, comma-separated).
  Unset = `OWNER_EMAILS`; both unset = nobody (fail-closed). Hernán and JD are
  recorded but can't open «Actividad».
- **What is recorded**: every admin session of every user (Jared included),
  typed values included (debugging a price needs the number he typed).
  Passwords are masked by rrweb. Public storefront visitors are not recorded.
- **Retention**: recordings 90 days, logs 365 days (`/jobs/audit/prune`, daily
  from the storefront repo's Actions).
- **Notice**: a one-time banner tells each user the app keeps a log and records
  the screen to fix errors (LFPDPPP: employees should be told). Jared can drop it.
- **Shared login caveat**: Hernán works as impagtodoparaelcampo@gmail.com, the
  same login Jared's Chrome Profile 3 has. The log stores device (user agent)
  and IP so the two can be told apart; a personal login for Hernán fixes it.

## What gets stored

| Table / place | One row per | Size control |
|---|---|---|
| `audit_change` | row inserted/updated/deleted through SQLAlchemy (ORM flush) or a bulk `query.update/delete` | only changed columns; text cut at 2,000 chars; timestamps-only changes skipped; noisy tables skipped |
| `audit_request` | mutating request (POST/PUT/PATCH/DELETE), and any request answered ≥ 400 by a known user/job, every 5xx | request body (≤ 4 KB, secrets redacted) and response detail only when it failed; traceback on 5xx |
| `client_event` | error the person saw in the browser: API error (the exact message shown), JS error, unhandled promise, crashed screen, error/warning toast, `alert()`, session expired | batched; message ≤ 1,000 chars, stack ≤ 4,000 |
| `replay_session` | browser tab session (new after 30 min idle) | metadata only |
| R2 `replays/<day>/<session>/<seq>.json.gz` | 15 s of rrweb events (or 300 KB) | gzip in the browser |

Links: the browser sends `X-Replay-Session` and `X-Client-Request-Id` on every
API call, so a server error, a data change and a client error all point at the
same moment of the same recording.

## Functions and what a real user will try (acceptance criteria, *inferred*)

### Recording (all admin users)
1. Recording starts after login, stops at logout, and survives reloads within
   30 min (same session, new full snapshot). *inferred*: two tabs = two sessions;
   back/refresh mid-form keeps recording; phone width records; a slow 3G phone
   doesn't freeze (upload is async, failures retried, buffer capped at 3 MB).
2. Not recorded: the login screen before sign-in, the «Actividad» screens
   themselves (no recording of the player), DISABLE_AUTH dev mode.
3. Upload failure or backend down never shows an error to the user and never
   blocks a click. *inferred*: offline for 5 min then back → chunks resent.
4. Closing the tab sends the last chunk (keepalive when ≤ 60 KB).

### Error capture
5. Every `apiRequest` failure → `client_event` with the message the person saw,
   status, method, path, server detail. Network down (status 0) too.
6. Raw `fetch` calls to the API (hooks that don't use apiRequest) → captured by
   the fetch wrapper (status + path).
7. `window.onerror`, unhandled rejections, `ScreenErrorBoundary` crashes,
   error/warning toasts, `alert()` → captured. *inferred*: the same message as a
   toast right after the API error is not stored twice.
8. Server 5xx → `audit_request` with traceback; the client event links to it.
9. Errors are sent within ~2 s (not on the 15 s replay tick) and trigger an
   early replay flush so the seconds before the error are saved.

### Change log
10. Any product/price/quote/page/task change made through the API is stored
    with who, when, table, row, label (name/title/folio/handle), field old → new.
11. Jobs (`X-Job-Token`/`X-API-Key`) and scripts are attributed as `job:<path>`
    / `script`, not to a person.
12. A failed request (rolled back) leaves no change rows (same transaction).
13. Bulk `query.update()` (POS stock, finance) is stored as one row with the
    values and how many rows matched.

### «Actividad» screen (viewer only, under Más)
14. **Errores**: grouped by message; filters persona, días (1/7/30/90), tipo,
    buscar. Shows times, people, last seen, «Ver grabación» at that second.
    Expand → each occurrence with path, status, server detail, traceback.
    *inferred*: search is case- and accent-insensitive («Hernan» = «Hernán»,
    «minimo» = «mínimo»); partial words match; empty/very long search OK.
15. **Cambios**: newest first, load more; filters persona, qué (product, quote,
    page…), días, buscar by name/folio/id. Each row: who, when, action,
    «Producto #979 KIT SOLAR…», «precio: 26,808.40 → 22,241.38». Link to the
    recording when there is one.
16. **Sesiones**: persona, días, solo con errores; who, start, duration, last
    page, errors, device. Click → player.
17. **Player**: plays from the start or from `?t=`; side list of errors,
    requests and changes on that session's timeline; click one → seek there.
    Speed, pause, skip inactivity. *inferred*: a session whose chunks expired
    says so instead of a blank player; a 1-hour session loads progressively.
18. Non-viewers who open `/actividad` see «sólo para Jared», and the API answers
    403. Empty states: «Sin errores en estos días» etc. Loading and error states
    on each tab. Mobile width: lists stack, player scales down.

## Verify plan (run before merge, again on prod after deploy)

Local: Postgres 17 with a pg_dump of prod (real data size), backend on it with
local-disk replay storage, admin app on it.
- V1 Sign in, edit product 979 price, save → Cambios shows «precio» old → new by
  that user, linked to the session; Sesiones lists it with duration.
- V2 Save a price below the floor (the real «abajo del costo» block) → Errores
  shows the exact message, 1 vez, «Ver grabación» opens at that moment.
- V3 Force a 500 (bad payload on a route that crashes) → Errores shows it with
  traceback.
- V4 Throw a JS error in the console and crash a screen → both captured.
- V5 Kill the backend for 1 min while clicking → no visible error from the
  recorder; after restart the chunks arrive; replay is continuous.
- V6 Reload mid-session → same session; replay continues across the reload.
- V7 Non-viewer email → `/actividad` blocked in UI and 403 from the API.
- V8 Search «hernan», «MÍNIMO», «979», «kit solar» → expected rows.
- V9 Job call (`/jobs/bombeo-sheet-sync` dry-run style local) → attributed to job.
- V10 Prune job deletes chunks/rows past retention, keeps the rest.
- V11 Phone width 390 px: recording works, Actividad usable.
- V12 Timing: a save with audit on vs off — overhead < 30 ms p50.
