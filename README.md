# Darb RevOps dashboards

A small self-hosted web app with three dashboards (SDR, BDM, CSM), read from HubSpot with one read-only key. People sign in to the app itself, so they need neither a Claude account nor a HubSpot seat. Admins decide who can open which dashboard.

- **SDR:** contacts owned by the SDRs team, with their companies' client tier. Filters: create date, owner assign date, contact owner, lead source.
- **BDM:** deals owned by the BDMs team. Filters: create date, owner assign date, deal owner, lead source, contact owner, deal stage, pipeline, client tier.
- **CSM:** records of the CSMs custom object owned by the CSMs team. Filters: create date, owner assign date, owner, stage, client tier, churn reason.

Date filters offer today, yesterday, this and last week (weeks start Sunday), this and last month, and any time, in the Asia/Riyadh time zone.

## How it works

- `sync.py` pulls the three datasets from HubSpot into `data/cache.json`: a change-only pull every hour at ten past, and a full rebuild nightly at 02:00. The previous data keeps being served during a pull. If no pull succeeds for 36 hours, the cache is deleted rather than served stale.
- The cache holds record IDs, owner IDs, dates, picklist labels, Monthly TPV, Active Cards and (if `include_amounts` is on) deal amounts. No contact names, emails, phone numbers or company names.
- `dashboards.py` filters and counts on the server. The browser only receives totals for a dashboard the signed-in person may open; raw records never leave the server.
- `auth.py` keeps users, roles and dashboard access in `data/users.json`, and every sign-in, dashboard opened, refresh and access change in `data/audit.log`.

## Access control

Two roles:

- **Admin:** every dashboard, the admin panel (people and access, refresh, rebuild, audit log).
- **Viewer:** only the dashboards ticked for them.

Two ways to sign in (`auth_mode` in `config.json`):

- `password` (default): email and password, at least 12 characters, hashed. Five wrong tries lock that email for 15 minutes.
- `header`: put the app behind your SSO or Cloudflare Access, which does the sign-in and passes the person's email in a header (`sso_header`, default `Cf-Access-Authenticated-User-Email`). The app still checks that email against its own user list and dashboard access. Use this only when the app listens on 127.0.0.1 and the proxy is the only way in.

### Recommended: Cloudflare checks identity, no app sign-in

Set `"auth_mode": "header"` in `config.json`. The app then shows no login screen and stores no passwords. Cloudflare Access confirms who the person is (Darb Google or Microsoft account, or a one-time email code) and passes their email to the app; the app shows only the dashboards you gave that email. Manage people from the server:

```bash
python manage.py add-user sara@darbpay.com --name "Sara" --role viewer --dashboards sdr --no-password
python manage.py add-user ali@darbpay.com --role viewer --dashboards bdm,csm --no-password
python manage.py add-user you@darbpay.com --role admin --no-password
python manage.py disable-user sara@darbpay.com
python manage.py remove-user sara@darbpay.com
python manage.py list-users
```

Run these as the app's user with `DARB_DATA_DIR` set; changes apply on the person's next page load, no restart needed. Someone Cloudflare lets through but who isn't on this list sees "You don’t have access".

In header mode the app trusts the email header, so it must be reachable only through the Cloudflare Tunnel: keep `bind` at `127.0.0.1` and open no ports.

Cloudflare setup (free plan, up to 50 users):

1. Zero Trust → Networks → Tunnels: create a tunnel, install `cloudflared` on the server, add a public hostname (e.g. `dashboards.darbpay.com`) pointing to `http://127.0.0.1:5005`.
2. Zero Trust → Access → Applications: add that hostname as a self-hosted application with a policy that allows only emails ending in `@darbpay.com`, and choose a sign-in method (Google Workspace, Microsoft, or one-time PIN).

### Or: app sign-in with passwords

Create the first admin from the server:

```bash
python manage.py add-user you@darbpay.com --name "Your Name" --role admin
python manage.py add-user sdr.manager@darbpay.com --role viewer --dashboards sdr
```

After that, add and edit people in the admin panel.

## HubSpot key

Create a dedicated private app in HubSpot with read-only scopes and nothing else:

- `crm.objects.contacts.read`, `crm.objects.companies.read`, `crm.objects.deals.read`
- `crm.objects.custom.read` (the CSMs object)
- `crm.objects.owners.read`
- `crm.schemas.contacts.read`, `crm.schemas.deals.read`, `crm.schemas.custom.read` (picklist labels)

For the Marketing dashboard’s **Email sequences** report also add `sales-email-read` (sequence email activities) and, for sequence names instead of IDs, `automation.sequences.read`. Meetings are read with the contact scopes. If one is missing, only that report shows the error; the rest keeps working.

For the **Admin audit** dashboard (admins only) also add, all read-only: `settings.users.read` and `settings.users.teams.read` (users, permission sets, teams), `account-info.security.read` (logins, security activity, audit log, API usage; needs Enterprise), `crm.lists.read` (lists), and `crm.schemas.companies.read` (company properties). Each part that can’t be read shows its own error; the rest of the dashboard still works.

Confirm the list on a key created with only these scopes before going live. Put the key only in the environment variable `HUBSPOT_TOKEN` on the server: never in a file in this folder, a config or a log. Rotate it every 90 days.

## Run it locally (to try it)

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json        # set "secure_cookies": false to try it over plain http
export HUBSPOT_TOKEN=...                  # the read-only key
export FLASK_SECRET_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")
python manage.py add-user you@darbpay.com --role admin
python app.py                             # http://127.0.0.1:5005
```

The first full pull starts on launch. Dashboards say "No data yet" until it finishes.

## Production (Linux server)

1. Create a `darb` user, copy this folder to `/opt/darb-dashboards`, create the virtualenv and install `requirements.txt`.
2. Create `/var/lib/darb-dashboards` owned by `darb` (cache, users, audit log live here; use an encrypted disk).
3. Put `HUBSPOT_TOKEN` and `FLASK_SECRET_KEY` in `/etc/darb-dashboards.env` (`chmod 600`, owned by root).
4. Install `deploy/darb-dashboards.service`, then `systemctl enable --now darb-dashboards`.
5. Put an HTTPS reverse proxy (nginx, Caddy, or Cloudflare Tunnel with Access) in front of `127.0.0.1:5005`. Keep the app off the public interface.
6. Create the first admin with `manage.py` as the `darb` user, with `DARB_DATA_DIR=/var/lib/darb-dashboards`.

Run one gunicorn worker only (`-w 1`): the sync scheduler lives inside the app process. Don't restart the app or rebuild the cache while a full pull is running; the admin panel shows when one is.

## Railway (one service per dashboard, Cloudflare sign-in)

Each dashboard runs as its own Railway service from the same GitHub repo, with its own address (for example `sdr.dashboards.darbpay.com`), its own volume and its own Cloudflare Access application. Access is managed only in Cloudflare: whoever that application's policy allows can open that dashboard.

Per service, in Railway:

1. New → GitHub repo → `darb-dashboards`. `railway.json` sets the start command, a `/healthz` health check and one replica.
2. Add a volume mounted at `/data`.
3. Variables (mark `HUBSPOT_TOKEN` and `FLASK_SECRET_KEY` as sealed):

| Variable | Example |
| --- | --- |
| `DARB_DASHBOARD` | `sdr` (or `bdm`, `csm`) |
| `DARB_AUTH_MODE` | `cloudflare` |
| `CF_ACCESS_TEAM_DOMAIN` | `darb.cloudflareaccess.com` (Zero Trust → Settings → Custom pages: your team domain) |
| `CF_ACCESS_AUD` | The Application Audience (AUD) tag of this dashboard's Access application |
| `DARB_ADMINS` | `you@darbpay.com` (comma-separated; admins get the refresh and audit page) |
| `DARB_DATA_DIR` | `/data` |
| `HUBSPOT_TOKEN` | The read-only key |
| `FLASK_SECRET_KEY` | A random 64-character string |

4. Settings → Networking → Custom domain: add `sdr.dashboards.darbpay.com` and create the CNAME Railway shows in Cloudflare DNS, proxied (orange cloud).
5. In Cloudflare Zero Trust → Access → Applications, add a self-hosted application for that hostname, with a policy listing the people or group allowed, and copy its AUD tag into `CF_ACCESS_AUD`.

Railway also gives each service a public `*.up.railway.app` address that Cloudflare doesn't cover. In `cloudflare` mode the app checks the signed Cloudflare Access token on every request (signature, audience, issuer, expiry) and refuses anything without one, so that address shows only "Open this dashboard from its company link". Don't run on Railway or any public host in `header` mode.

## Marketing spend from a Google Sheet (cost per lead)

The SDR dashboard’s **Cost per lead** tab reads spend from one tab of a Google Sheet, read-only, at every pull.

1. Google Cloud: create a project, enable the Google Sheets API, create a service account and a JSON key.
2. Share the sheet with the service account’s email as Viewer.
3. Railway variables: `GOOGLE_SA_JSON` (the whole JSON key, sealed), `GOOGLE_SHEET_ID` (from the sheet’s address), optionally `GOOGLE_SHEET_TAB` (default `Spend`).

The tab’s first row names the columns: **Channel** and **Spend**, plus either **From** and **To** dates, or a single **Date**, **Week** (its first day) or **Month** (e.g. `2026-11`). Channel names must match HubSpot’s Lead source values exactly. A sheet problem never stops the HubSpot pull; the last good spend is kept and the tab shows the error.

## Ad spend straight from the ad platforms (read-only)

Each platform switches on when its Railway variables are set. Seal every token and secret. Spend is fetched daily: all history on the nightly rebuild, the last 30 days on each hourly pull. A channel connected by API ignores its rows in the Google Sheet, so nothing is counted twice. **Admin panel → Marketing spend** shows each source’s status.

| Platform | Variables | Where to get them |
| --- | --- | --- |
| Meta | `META_ACCESS_TOKEN`, `META_AD_ACCOUNT_IDS` | Business Settings → Users → System users: add a system user, assign the ad account (view performance), Generate token with `ads_read`. Account ID from Ads Manager (`act_…`). |
| Google Ads | `GOOGLE_ADS_DEVELOPER_TOKEN`, `GOOGLE_ADS_CLIENT_ID`, `GOOGLE_ADS_CLIENT_SECRET`, `GOOGLE_ADS_REFRESH_TOKEN`, `GOOGLE_ADS_CUSTOMER_IDS`, optional `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | Developer token: Google Ads manager account → Tools → API Center. OAuth client: Google Cloud → APIs & Services → Credentials (enable the Google Ads API). Refresh token: authorise that client once with the `https://www.googleapis.com/auth/adwords` scope. Customer ID: top of Google Ads. |
| LinkedIn | `LINKEDIN_AD_ACCOUNT_IDS` and `LINKEDIN_ACCESS_TOKEN`, or `LINKEDIN_CLIENT_ID` + `LINKEDIN_CLIENT_SECRET` + `LINKEDIN_REFRESH_TOKEN` | LinkedIn developer app with the Advertising API product and `r_ads_reporting`. Access tokens last 60 days; a refresh token keeps it working for a year. Account ID from Campaign Manager. |
| TikTok | `TIKTOK_ACCESS_TOKEN`, `TIKTOK_ADVERTISER_IDS` | TikTok for Business developer app with Reporting permission; authorise the advertiser to get a long-lived access token. Advertiser ID from TikTok Ads Manager. |
| Snapchat | `SNAPCHAT_CLIENT_ID`, `SNAPCHAT_CLIENT_SECRET`, `SNAPCHAT_REFRESH_TOKEN`, `SNAPCHAT_AD_ACCOUNT_IDS` | Snap Business Manager → Business Details → OAuth app; authorise once with the `snapchat-marketing-api` scope to get a refresh token. Ad account ID from Ads Manager. |

Currency: set `<PLATFORM>_CURRENCY` (`META`, `GOOGLE_ADS`, `LINKEDIN`, `TIKTOK`, `SNAPCHAT`) if an account doesn’t bill in SAR; USD converts at `FX_USD_SAR` (default 3.75), other currencies need `FX_<CUR>_SAR`. Spend lands under the lead sources Facebook, Google Ads, LinkedIn, TikTok and Snapchat; change one with `<PLATFORM>_CHANNEL`. Several accounts per platform: comma-separate the IDs.

## Settings (`config.json`)

| Setting | What it does |
| --- | --- |
| `dashboards` | Which dashboards this deployment serves and pulls (`DARB_DASHBOARD` on Railway). |
| `auth_mode` | `password`, `header` (private network or tunnel only) or `cloudflare` (checks Cloudflare's signed token; required on public hosts). |
| `cf_team_domain`, `cf_aud`, `admins`, `use_user_list` | Cloudflare mode: team domain, application AUD tag, admin emails, and whether emails must also be in the app's user list. |
| `teams` | HubSpot team IDs for SDRs, BDMs and CSMs. Records whose owner's main team matches are pulled. |
| `csm_object` | The CSMs custom object's type name. |
| `history_start` | Oldest create date pulled. |
| `include_amounts` | Show deal amounts on BDM (won and open amount). |
| `won_stage_ids`, `lost_stage_ids` | Deal stages to count as won or lost when the pipeline settings don't mark them closed. |
| `sync_minutes`, `sync_offset_minutes`, `full_rebuild_at`, `max_cache_age_hours` | Refresh schedule and retention. |
| `auth_mode`, `sso_header`, `session_hours`, `secure_cookies` | Sign-in. |

Changing `teams`, `csm_object` or `history_start` makes the next pull a full one. Restart the app after editing.

## Endpoints

| Endpoint | Method | Who | Purpose |
| --- | --- | --- | --- |
| `/healthz` | GET | anyone | Health check for the host; returns `ok`, no data |
| `/`, `/d/<sdr|bdm|csm>` | GET | signed in, with access | Picker and dashboards |
| `/api/data/<dash>` | GET | signed in, with access | Totals for one dashboard and its filters |
| `/api/status` | GET | signed in | Pull state |
| `/api/refresh`, `/api/clear-cache` | POST | admin | Start a pull now, or rebuild from scratch |
| `/admin`, `/admin/users`, `/admin/users/delete` | GET, POST | admin | People, access, audit log |

POSTs are refused unless they come from the app's own pages (same-origin check plus a CSRF token).


### Google Sheet: the simple way (no Google Cloud)
In the sheet: **File → Share → Publish to web**, pick the **Spend** tab and **Comma-separated values (.csv)**, click **Publish**, and copy the link. In Railway add **`GOOGLE_SHEET_CSV_URL`** with that link (seal it). Only docs.google.com links are accepted. The link is unguessable but works for anyone who has it, so keep it private; unpublish in the same menu to cut it off. If `GOOGLE_SHEET_CSV_URL` is set, it’s used instead of the service account.


### Signups & activation (client data sheet)
Publish the data tab as CSV (File → Share → Publish to web → the tab → Comma-separated values) and add the link in Railway as **`SIGNUP_SHEET_CSV_URL`**; add `sgn` to `DARB_DASHBOARD`. Personal columns are dropped when the sheet is read, but a published tab is readable by anyone with the link, so publish a tab without them, for example `=QUERY('All-Time BigQuery Data'!A:AX,"select K,L,M,O,P,Q,R,S,T,U,V,W,X,Y,Z,AA,AB,AC,AD,AE,AF,AG,AH,AI,AJ,AK,AL,AM,AO,AU",1)`. If dates are written like 03/04/2026 and the app guesses the order wrong, set `SHEET_DATE_ORDER` to `dmy` or `mdy`.

To make the Sheet row in signup lists open the sheet at that row, add **`SIGNUP_SHEET_EDIT_URL`** in Railway: the normal link of the **All-Time BigQuery Data** tab (open the tab, copy the address bar; it contains `#gid=`). Only people with access to the sheet can open it.

### HubSpot health
Add `hsh` to `DARB_DASHBOARD`. It reads every contact with a KYC ID, with its company, deal and CSM links, at every pull (about a minute). It uses the scopes the app already has (contacts, companies, deals and the CSM custom object). The data sheet comparison uses `SIGNUP_SHEET_CSV_URL`, and the sheet-row links use `SIGNUP_SHEET_EDIT_URL`.

### Open in HubSpot (HubSpot health)
Needs the `crm.lists.write` scope on the private app (lists only; records are never changed). Lists are named “Dashboard: …”. Simple checks become active lists; comparisons and date-filtered numbers become static lists refreshed on each click. Shown to admins and to people with “Can export lists”.

### CSM → TPV
Reads the CSM records’ own TPV fields at every pull (This/Last Week, Month, Quarter and Year TPV, All Time TPV), and on the daily rebuild HubSpot’s history of the “Last …” fields, to build period-over-period history. Needs no new scope. History is kept in the stored data across rebuilds.

### CSM → Auth & Transactions
Same pull as TPV: the CSM records’ This/Last Week, Month, Quarter and Year Transactions and Auth rate, All Time Transactions, and on the daily rebuild HubSpot’s history of the “Last …” fields.
