"""Daily ad spend, read-only, straight from each ad platform's reporting API.

Each platform switches on only when its Railway variables are set (seal every token and secret):

  Meta        META_ACCESS_TOKEN, META_AD_ACCOUNT_IDS (comma-separated, with or without act_)
  Google Ads  GOOGLE_ADS_DEVELOPER_TOKEN, GOOGLE_ADS_CLIENT_ID, GOOGLE_ADS_CLIENT_SECRET, GOOGLE_ADS_REFRESH_TOKEN,
              GOOGLE_ADS_CUSTOMER_IDS (comma-separated, digits only), optional GOOGLE_ADS_LOGIN_CUSTOMER_ID (manager account)
  LinkedIn    LINKEDIN_AD_ACCOUNT_IDS and either LINKEDIN_ACCESS_TOKEN, or LINKEDIN_CLIENT_ID + LINKEDIN_CLIENT_SECRET + LINKEDIN_REFRESH_TOKEN
  TikTok      TIKTOK_ACCESS_TOKEN, TIKTOK_ADVERTISER_IDS
  Snapchat    SNAPCHAT_CLIENT_ID, SNAPCHAT_CLIENT_SECRET, SNAPCHAT_REFRESH_TOKEN, SNAPCHAT_AD_ACCOUNT_IDS

Currency: each platform's spend is in its account currency. Set <PLATFORM>_CURRENCY (META, GOOGLE_ADS, LINKEDIN, TIKTOK, SNAPCHAT)
to SAR (default) or e.g. USD; non-SAR amounts are converted with FX_<CUR>_SAR (FX_USD_SAR defaults to 3.75).
Channel names default to HubSpot's lead sources (Facebook, Google Ads, LinkedIn, TikTok, Snapchat); override with
<PLATFORM>_CHANNEL. API versions can be overridden with GOOGLE_ADS_API_VERSION, META_API_VERSION, LINKEDIN_VERSION.
"""
import json
import logging
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

log = logging.getLogger("darb.ads")
TIMEOUT = 60


class AdError(RuntimeError):
    pass


def env(name, default=""):
    return os.environ.get(name, default).strip()


def ids(name):
    return [x.strip() for x in env(name).split(",") if x.strip()]


def _get(url, **kw):
    for attempt in range(4):
        r = requests.get(url, timeout=TIMEOUT, **kw)
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** attempt * 2)
            continue
        return r
    return r


def _post(url, **kw):
    for attempt in range(4):
        r = requests.post(url, timeout=TIMEOUT, **kw)
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** attempt * 2)
            continue
        return r
    return r


def _fail(platform, r):
    try:
        j = r.json()
        msg = j.get("error", {}).get("message") if isinstance(j.get("error"), dict) else j.get("message") or j.get("error_description") or j.get("error")
    except ValueError:
        msg = None
    raise AdError(f"{platform} answered {r.status_code}" + (f": {str(msg)[:200]}" if msg else "."))


def _chunks(start, end, days):
    """[start, end] inclusive, in pieces of at most `days` days."""
    while start <= end:
        stop = min(end, start + timedelta(days=days - 1))
        yield start, stop
        start = stop + timedelta(days=1)


# ---------------------------------------------------------------- platforms: each returns {date iso: amount in account currency}
def meta(start, end):
    token, accounts = env("META_ACCESS_TOKEN"), ids("META_AD_ACCOUNT_IDS")
    ver = env("META_API_VERSION", "v21.0")
    out = defaultdict(float)
    for acct in accounts:
        acct = acct if acct.startswith("act_") else f"act_{acct}"
        for a, b in _chunks(start, end, 90):
            url = f"https://graph.facebook.com/{ver}/{acct}/insights"
            params = {"fields": "spend", "level": "account", "time_increment": 1, "limit": 500,
                      "time_range": json.dumps({"since": a.isoformat(), "until": b.isoformat()}), "access_token": token}
            while url:
                r = _get(url, params=params)
                if not r.ok:
                    _fail("Meta", r)
                j = r.json()
                for row in j.get("data", []):
                    out[row["date_start"]] += float(row.get("spend") or 0)
                url, params = j.get("paging", {}).get("next"), None
    return out


def google_ads(start, end):
    ver = env("GOOGLE_ADS_API_VERSION", "v21")
    r = _post("https://oauth2.googleapis.com/token", data={"grant_type": "refresh_token", "client_id": env("GOOGLE_ADS_CLIENT_ID"),
                                                            "client_secret": env("GOOGLE_ADS_CLIENT_SECRET"), "refresh_token": env("GOOGLE_ADS_REFRESH_TOKEN")})
    if not r.ok:
        _fail("Google Ads sign-in", r)
    headers = {"Authorization": f"Bearer {r.json()['access_token']}", "developer-token": env("GOOGLE_ADS_DEVELOPER_TOKEN"), "Content-Type": "application/json"}
    if env("GOOGLE_ADS_LOGIN_CUSTOMER_ID"):
        headers["login-customer-id"] = env("GOOGLE_ADS_LOGIN_CUSTOMER_ID").replace("-", "")
    out = defaultdict(float)
    for cid in ids("GOOGLE_ADS_CUSTOMER_IDS"):
        cid = cid.replace("-", "")
        q = f"SELECT segments.date, metrics.cost_micros FROM customer WHERE segments.date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'"
        r = _post(f"https://googleads.googleapis.com/{ver}/customers/{cid}/googleAds:searchStream", headers=headers, json={"query": q})
        if not r.ok:
            _fail("Google Ads", r)
        batches = r.json()
        for batch in batches if isinstance(batches, list) else [batches]:
            for row in batch.get("results", []):
                out[row["segments"]["date"]] += int(row.get("metrics", {}).get("costMicros") or 0) / 1_000_000
    return out


def _linkedin_token():
    if env("LINKEDIN_REFRESH_TOKEN"):
        r = _post("https://www.linkedin.com/oauth/v2/accessToken", data={"grant_type": "refresh_token", "refresh_token": env("LINKEDIN_REFRESH_TOKEN"),
                                                                          "client_id": env("LINKEDIN_CLIENT_ID"), "client_secret": env("LINKEDIN_CLIENT_SECRET")})
        if not r.ok:
            _fail("LinkedIn sign-in", r)
        return r.json()["access_token"]
    return env("LINKEDIN_ACCESS_TOKEN")


def linkedin(start, end):
    token = _linkedin_token()
    headers = {"Authorization": f"Bearer {token}", "LinkedIn-Version": env("LINKEDIN_VERSION", "202506"), "X-Restli-Protocol-Version": "2.0.0"}
    out = defaultdict(float)
    accounts = ",".join(f"urn%3Ali%3AsponsoredAccount%3A{a}" for a in ids("LINKEDIN_AD_ACCOUNT_IDS"))
    for a, b in _chunks(start, end, 90):
        rng = f"(start:(year:{a.year},month:{a.month},day:{a.day}),end:(year:{b.year},month:{b.month},day:{b.day}))"
        url = (f"https://api.linkedin.com/rest/adAnalytics?q=analytics&pivot=ACCOUNT&timeGranularity=DAILY"
               f"&dateRange={rng}&accounts=List({accounts})&fields=costInLocalCurrency,dateRange")
        r = _get(url, headers=headers)
        if not r.ok:
            _fail("LinkedIn", r)
        for el in r.json().get("elements", []):
            s = el["dateRange"]["start"]
            out[date(s["year"], s["month"], s["day"]).isoformat()] += float(el.get("costInLocalCurrency") or 0)
    return out


def tiktok(start, end):
    headers = {"Access-Token": env("TIKTOK_ACCESS_TOKEN")}
    out = defaultdict(float)
    for adv in ids("TIKTOK_ADVERTISER_IDS"):
        for a, b in _chunks(start, end, 30):
            page = 1
            while True:
                params = {"advertiser_id": adv, "report_type": "BASIC", "data_level": "AUCTION_ADVERTISER",
                          "dimensions": json.dumps(["stat_time_day"]), "metrics": json.dumps(["spend"]),
                          "start_date": a.isoformat(), "end_date": b.isoformat(), "page": page, "page_size": 1000}
                r = _get("https://business-api.tiktok.com/open_api/v1.3/report/integrated/get/", headers=headers, params=params)
                if not r.ok:
                    _fail("TikTok", r)
                j = r.json()
                if j.get("code") not in (0, None):
                    raise AdError(f"TikTok answered code {j.get('code')}: {str(j.get('message'))[:200]}")
                data = j.get("data") or {}
                for row in data.get("list", []):
                    out[row["dimensions"]["stat_time_day"][:10]] += float(row.get("metrics", {}).get("spend") or 0)
                info = data.get("page_info") or {}
                if page >= int(info.get("total_page") or 1):
                    break
                page += 1
    return out


def snapchat(start, end):
    r = _post("https://accounts.snapchat.com/login/oauth2/access_token", data={"grant_type": "refresh_token", "client_id": env("SNAPCHAT_CLIENT_ID"),
                                                                                "client_secret": env("SNAPCHAT_CLIENT_SECRET"), "refresh_token": env("SNAPCHAT_REFRESH_TOKEN")})
    if not r.ok:
        _fail("Snapchat sign-in", r)
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    out = defaultdict(float)
    for acct in ids("SNAPCHAT_AD_ACCOUNT_IDS"):
        info = _get(f"https://adsapi.snapchat.com/v1/adaccounts/{acct}", headers=headers)
        tzname = "Asia/Riyadh"
        if info.ok:
            try:
                tzname = info.json()["adaccounts"][0]["adaccount"].get("timezone") or tzname
            except (KeyError, IndexError, ValueError):
                pass
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tzname)
        for a, b in _chunks(start, end, 31):
            st = datetime(a.year, a.month, a.day, tzinfo=tz).isoformat()
            en = (datetime(b.year, b.month, b.day, tzinfo=tz) + timedelta(days=1)).isoformat()
            r = _get(f"https://adsapi.snapchat.com/v1/adaccounts/{acct}/stats", headers=headers,
                     params={"granularity": "DAY", "fields": "spend", "start_time": st, "end_time": en})
            if not r.ok:
                _fail("Snapchat", r)
            for ts in r.json().get("timeseries_stats", []):
                for day in ts.get("timeseries_stat", {}).get("timeseries", []):
                    out[day["start_time"][:10]] += int(day.get("stats", {}).get("spend") or 0) / 1_000_000
    return out


PLATFORMS = {
    # key: (label, fetch function, variables that must all be set, default channel, currency variable prefix)
    "meta": ("Meta", meta, ["META_ACCESS_TOKEN", "META_AD_ACCOUNT_IDS"], "Facebook", "META"),
    "google": ("Google Ads", google_ads, ["GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET",
                                          "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_CUSTOMER_IDS"], "Google Ads", "GOOGLE_ADS"),
    "linkedin": ("LinkedIn", linkedin, ["LINKEDIN_AD_ACCOUNT_IDS"], "LinkedIn", "LINKEDIN"),
    "tiktok": ("TikTok", tiktok, ["TIKTOK_ACCESS_TOKEN", "TIKTOK_ADVERTISER_IDS"], "TikTok", "TIKTOK"),
    "snapchat": ("Snapchat", snapchat, ["SNAPCHAT_CLIENT_ID", "SNAPCHAT_CLIENT_SECRET", "SNAPCHAT_REFRESH_TOKEN", "SNAPCHAT_AD_ACCOUNT_IDS"], "Snapchat", "SNAPCHAT"),
}


def enabled():
    on = []
    for key, (label, fn, need, chan, cur) in PLATFORMS.items():
        if all(env(v) for v in need) and (key != "linkedin" or env("LINKEDIN_ACCESS_TOKEN") or env("LINKEDIN_REFRESH_TOKEN")):
            on.append(key)
    return on


def _rate(prefix):
    cur = env(f"{prefix}_CURRENCY", "SAR").upper()
    if cur == "SAR":
        return 1.0
    raw = env(f"FX_{cur}_SAR", "3.75" if cur == "USD" else "")
    if not raw:
        raise AdError(f"Spend is in {cur}; set FX_{cur}_SAR to convert it to SAR.")
    return float(raw)


def pull(start, end):
    """({channel: {date: SAR}}, {platform: status}) for every enabled platform. A failing platform never stops the others."""
    spend, status = {}, {}
    for key in enabled():
        label, fn, need, chan, prefix = PLATFORMS[key]
        channel = env(f"{prefix}_CHANNEL", chan)
        try:
            rate = _rate(prefix)
            days = fn(start, end)
            spend[channel] = {d: round(v * rate, 2) for d, v in days.items()}
            status[key] = {"label": label, "channel": channel, "status": "ok", "days": len(days), "total": round(sum(days.values()) * rate)}
        except AdError as e:
            log.error("%s spend: %s", label, e)
            status[key] = {"label": label, "channel": channel, "status": "error", "error": str(e)}
        except Exception as e:  # network trouble, unexpected answer shape
            log.error("%s spend: %s: %s", label, type(e).__name__, str(e)[:200])
            status[key] = {"label": label, "channel": channel, "status": "error", "error": f"{type(e).__name__}; see the server log."}
    return spend, status
