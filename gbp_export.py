#!/usr/bin/env python3
"""
GBP Data Extractor
==================

One-shot exporter for a Google Business Profile you manage.

Pulls, in a single run:
  - All business info (name, address, phone, categories, description,
    hours, service area, attributes, links, lat/lng, place ID, ...)
  - ALL reviews (with star ratings, dates, and owner replies)
  - Photo / media counts (owner + customer)
  - Performance metrics (impressions, calls, website clicks, directions,
    bookings, conversations) over a selectable date range
  - Top search keywords that surfaced the profile
  - Q&A (questions + answers)

...and writes everything to an export folder:
  exports/<business>-<date>/
    report.md    <- one LLM-ready file: paste this into Claude / ChatGPT
    data.json    <- full raw data (incl. daily performance time series)
    reviews.csv  <- all reviews as a spreadsheet

Usage:
  python gbp_export.py                          # interactive, last 30 days
  python gbp_export.py --days 90                # last 90 days of performance
  python gbp_export.py --start 2026-07-01 --end 2026-07-31
  python gbp_export.py --location "Final Touch" # skip the location picker
  python gbp_export.py --from-html export.html  # convert a Pleper export instead

First-time setup (see README.md for the full walkthrough):
  1. Create a Google Cloud project, enable the Business Profile APIs,
     and request API access (default quota is 0 until approved).
  2. Create an OAuth "Desktop app" client and save it as client_secret.json
     next to this script.
  3. Run the script; a browser window will ask you to sign in with the
     Google account that manages the profiles.
"""

import argparse
import csv
import json
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

SCOPES = ["https://www.googleapis.com/auth/business.manage"]
SCRIPT_DIR = Path(__file__).resolve().parent
CLIENT_SECRET_FILE = SCRIPT_DIR / "client_secret.json"
TOKEN_FILE = SCRIPT_DIR / "token.json"
EXPORT_ROOT = SCRIPT_DIR / "exports"

ACCOUNTS_API = "https://mybusinessaccountmanagement.googleapis.com/v1"
INFO_API = "https://mybusinessbusinessinformation.googleapis.com/v1"
V4_API = "https://mybusiness.googleapis.com/v4"
PERF_API = "https://businessprofileperformance.googleapis.com/v1"
QANDA_API = "https://mybusinessqanda.googleapis.com/v1"

# Every daily metric the Performance API exposes. Metrics that don't apply
# to a given business (e.g. food orders for a painter) just come back empty.
DAILY_METRICS = [
    "BUSINESS_IMPRESSIONS_DESKTOP_MAPS",
    "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH",
    "BUSINESS_IMPRESSIONS_MOBILE_MAPS",
    "BUSINESS_IMPRESSIONS_MOBILE_SEARCH",
    "BUSINESS_CONVERSATIONS",
    "BUSINESS_DIRECTION_REQUESTS",
    "CALL_CLICKS",
    "WEBSITE_CLICKS",
    "BUSINESS_BOOKINGS",
    "BUSINESS_FOOD_ORDERS",
    "BUSINESS_FOOD_MENU_CLICKS",
]

METRIC_LABELS = {
    "BUSINESS_IMPRESSIONS_DESKTOP_MAPS": "Impressions - Desktop Maps",
    "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH": "Impressions - Desktop Search",
    "BUSINESS_IMPRESSIONS_MOBILE_MAPS": "Impressions - Mobile Maps",
    "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": "Impressions - Mobile Search",
    "BUSINESS_CONVERSATIONS": "Messages / Conversations",
    "BUSINESS_DIRECTION_REQUESTS": "Direction Requests",
    "CALL_CLICKS": "Calls (tap-to-call)",
    "WEBSITE_CLICKS": "Website Clicks",
    "BUSINESS_BOOKINGS": "Bookings",
    "BUSINESS_FOOD_ORDERS": "Food Orders",
    "BUSINESS_FOOD_MENU_CLICKS": "Menu Clicks",
}

STAR_MAP = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}

# Read mask covering everything the Business Information API will return
# for a location.
LOCATION_READ_MASK = ",".join([
    "name", "languageCode", "storeCode", "title", "phoneNumbers",
    "categories", "storefrontAddress", "websiteUri", "regularHours",
    "specialHours", "serviceArea", "labels", "latlng", "openInfo",
    "metadata", "profile", "relationshipData", "moreHours", "serviceItems",
])


# --------------------------------------------------------------------------
# Auth + HTTP helpers
# --------------------------------------------------------------------------

def get_credentials():
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2.credentials import Credentials

    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(GoogleRequest())
            TOKEN_FILE.write_text(creds.to_json())
            return creds
        except Exception:
            pass  # fall through to a fresh login

    if not CLIENT_SECRET_FILE.exists():
        sys.exit(
            "ERROR: client_secret.json not found.\n"
            "Create an OAuth 'Desktop app' client in Google Cloud Console and "
            f"save it as {CLIENT_SECRET_FILE}.\nSee README.md for the setup steps."
        )
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    TOKEN_FILE.write_text(creds.to_json())
    return creds


def api_get(creds, url, params=None, ok_codes=(200,)):
    """GET with auth, retry/backoff on rate limits and transient errors."""
    headers = {"Authorization": f"Bearer {creds.token}"}
    for attempt in range(6):
        resp = requests.get(url, headers=headers, params=params, timeout=60)
        if resp.status_code in ok_codes:
            return resp.json()
        if resp.status_code in (429, 500, 502, 503):
            wait = 2 ** attempt
            print(f"    ...HTTP {resp.status_code}, retrying in {wait}s")
            time.sleep(wait)
            continue
        if resp.status_code in (403, 404):
            # Not fatal for optional data (e.g. Q&A disabled, no perf access)
            raise ApiError(resp.status_code, resp.text)
        resp.raise_for_status()
    raise ApiError(resp.status_code, resp.text)


class ApiError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}: {body[:300]}")


def paginate(creds, url, params, items_key):
    """Yield items across all pages of a list endpoint."""
    params = dict(params or {})
    while True:
        data = api_get(creds, url, params)
        for item in data.get(items_key, []):
            yield item
        token = data.get("nextPageToken")
        if not token:
            return
        params["pageToken"] = token


# --------------------------------------------------------------------------
# Fetchers
# --------------------------------------------------------------------------

def list_accounts(creds):
    return list(paginate(creds, f"{ACCOUNTS_API}/accounts", {"pageSize": 20}, "accounts"))


def list_locations(creds, account_name):
    return list(paginate(
        creds,
        f"{INFO_API}/{account_name}/locations",
        {"readMask": "name,title,storefrontAddress,metadata", "pageSize": 100},
        "locations",
    ))


def get_location_detail(creds, location_name):
    return api_get(creds, f"{INFO_API}/{location_name}",
                   {"readMask": LOCATION_READ_MASK})


def get_attributes(creds, location_name):
    try:
        data = api_get(creds, f"{INFO_API}/{location_name}/attributes")
        return data.get("attributes", [])
    except ApiError:
        return []


def get_reviews(creds, account_name, location_id):
    """All reviews via the v4 API, newest first, plus summary stats."""
    url = f"{V4_API}/{account_name}/{location_id}/reviews"
    reviews, summary = [], {}
    params = {"pageSize": 50}
    while True:
        data = api_get(creds, url, params)
        summary = {
            "averageRating": data.get("averageRating"),
            "totalReviewCount": data.get("totalReviewCount"),
        }
        reviews.extend(data.get("reviews", []))
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
        print(f"    ...{len(reviews)} reviews so far")
    return reviews, summary


def get_media_counts(creds, account_name, location_id):
    """Photo/video counts, split into owner-uploaded vs customer-uploaded."""
    counts = {}
    for kind, path in (("owner", "media"), ("customer", "media/customers")):
        try:
            data = api_get(creds, f"{V4_API}/{account_name}/{location_id}/{path}",
                           {"pageSize": 1})
            counts[kind] = data.get("totalMediaItemCount", 0)
        except ApiError:
            counts[kind] = None
    return counts


def get_performance(creds, location_id, start, end):
    """Daily time series for every metric over [start, end]."""
    params = [("dailyMetrics", m) for m in DAILY_METRICS]
    params += [
        ("dailyRange.start_date.year", start.year),
        ("dailyRange.start_date.month", start.month),
        ("dailyRange.start_date.day", start.day),
        ("dailyRange.end_date.year", end.year),
        ("dailyRange.end_date.month", end.month),
        ("dailyRange.end_date.day", end.day),
    ]
    data = api_get(creds, f"{PERF_API}/{location_id}:fetchMultiDailyMetricsTimeSeries", params)
    series = {}
    for wrapper in data.get("multiDailyMetricTimeSeries", []):
        for entry in wrapper.get("dailyMetricTimeSeries", []):
            metric = entry.get("dailyMetric")
            points = []
            for dv in entry.get("timeSeries", {}).get("datedValues", []):
                d = dv.get("date", {})
                points.append({
                    "date": f"{d.get('year')}-{d.get('month'):02d}-{d.get('day'):02d}",
                    "value": int(dv.get("value", 0)),
                })
            series[metric] = points
    return series


def get_search_keywords(creds, location_id, start, end):
    """Monthly top search keywords (Performance API reports these monthly)."""
    params = {
        "monthlyRange.start_month.year": start.year,
        "monthlyRange.start_month.month": start.month,
        "monthlyRange.end_month.year": end.year,
        "monthlyRange.end_month.month": end.month,
        "pageSize": 100,
    }
    url = f"{PERF_API}/{location_id}/searchkeywords/impressions/monthly"
    keywords = []
    for item in paginate(creds, url, params, "searchKeywordsCounts"):
        value = item.get("insightsValue", {})
        keywords.append({
            "keyword": item.get("searchKeyword"),
            # Google returns either an exact value or a "threshold" (less than X)
            "impressions": value.get("value") or f"<{value.get('threshold', '?')}",
        })
    return keywords


def get_qanda(creds, location_id):
    try:
        return list(paginate(
            creds, f"{QANDA_API}/{location_id}/questions",
            {"pageSize": 10, "answersPerQuestion": 10}, "questions"))
    except ApiError:
        return []


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "business").lower()).strip("-") or "business"


def fmt_address(addr):
    if not addr:
        return ""
    parts = list(addr.get("addressLines", []))
    locality = ", ".join(x for x in [addr.get("locality"),
                                     addr.get("administrativeArea"),
                                     addr.get("postalCode")] if x)
    if locality:
        parts.append(locality)
    if addr.get("regionCode"):
        parts.append(addr["regionCode"])
    return ", ".join(parts)


def fmt_hours(hours):
    if not hours or not hours.get("periods"):
        return []
    lines = []
    for p in hours["periods"]:
        o, c = p.get("openTime", {}), p.get("closeTime", {})
        lines.append(f"{p.get('openDay', '?').title()}: "
                     f"{o.get('hours', 0):02d}:{o.get('minutes', 0):02d} - "
                     f"{c.get('hours', 0):02d}:{c.get('minutes', 0):02d}")
    return lines


def fmt_attribute(attr):
    aid = attr.get("name", "").split("/")[-1]
    if "values" in attr:
        vals = ", ".join(str(v) for v in attr["values"])
        return f"{aid}: {vals}"
    if "uriValues" in attr:
        vals = ", ".join(u.get("uri", "") for u in attr["uriValues"])
        return f"{aid}: {vals}"
    if "repeatedEnumValue" in attr:
        rev = attr["repeatedEnumValue"]
        parts = []
        if rev.get("setValues"):
            parts.append("yes: " + ", ".join(rev["setValues"]))
        if rev.get("unsetValues"):
            parts.append("no: " + ", ".join(rev["unsetValues"]))
        return f"{aid}: " + "; ".join(parts)
    return aid


def short_date(t):
    """'2026-07-01T12:00:00Z' -> '2026-07-01'; leave '2 months ago' alone."""
    t = t or ""
    return t[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", t) else t


def review_date(r):
    return short_date(r.get("createTime"))


def sum_series(points):
    return sum(p["value"] for p in points)


def monthly_rollup(series):
    """{metric: {YYYY-MM: total}} for a compact table in the report."""
    rollup = {}
    for metric, points in series.items():
        by_month = Counter()
        for p in points:
            by_month[p["date"][:7]] += p["value"]
        rollup[metric] = dict(sorted(by_month.items()))
    return rollup


# --------------------------------------------------------------------------
# Report builder
# --------------------------------------------------------------------------

def build_report(data):
    """Render everything into one Markdown document made for pasting into an LLM."""
    loc = data.get("location", {})
    out = []
    add = out.append

    title = loc.get("title") or data.get("business_name") or "Google Business Profile"
    add(f"# Google Business Profile Export: {title}")
    add(f"\n_Exported: {data['export_date']}_")
    if data.get("performance_range"):
        add(f"_Performance date range: {data['performance_range']}_")
    add("")

    # ---- Profile info ----
    add("## Business Information\n")
    meta = loc.get("metadata", {})
    cats = loc.get("categories", {})
    primary = (cats.get("primaryCategory") or {}).get("displayName")
    extra = [c.get("displayName") for c in cats.get("additionalCategories", [])]
    rows = [
        ("Business Name", title),
        ("Address", fmt_address(loc.get("storefrontAddress"))),
        ("Phone", (loc.get("phoneNumbers") or {}).get("primaryPhone")),
        ("Additional Phones", ", ".join((loc.get("phoneNumbers") or {}).get("additionalPhones", []))),
        ("Website", loc.get("websiteUri")),
        ("Primary Category", primary),
        ("Additional Categories", ", ".join(filter(None, extra))),
        ("Description", (loc.get("profile") or {}).get("description")),
        ("Opening Date", format_open_date(loc)),
        ("Status", (loc.get("openInfo") or {}).get("status")),
        ("Labels", ", ".join(loc.get("labels", []))),
        ("Store Code", loc.get("storeCode")),
        ("Latitude", (loc.get("latlng") or {}).get("latitude")),
        ("Longitude", (loc.get("latlng") or {}).get("longitude")),
        ("Place ID", meta.get("placeId")),
        ("Maps Link", meta.get("mapsUri")),
        ("New Review Link", meta.get("newReviewUri")),
    ]
    for label, value in rows:
        if value not in (None, ""):
            add(f"- **{label}:** {value}")

    sa = loc.get("serviceArea") or {}
    places = [p.get("placeName") for p in (sa.get("places") or {}).get("placeInfos", [])]
    if places:
        add(f"- **Service Area:** {', '.join(filter(None, places))}")

    hours = fmt_hours(loc.get("regularHours"))
    if hours:
        add("\n### Business Hours\n")
        for h in hours:
            add(f"- {h}")

    if loc.get("serviceItems"):
        add("\n### Services Listed\n")
        for item in loc["serviceItems"]:
            sid = item.get("structuredServiceItem", {}).get("serviceTypeId") \
                  or item.get("freeFormServiceItem", {}).get("label", {}).get("displayName")
            desc = item.get("structuredServiceItem", {}).get("description") \
                   or item.get("freeFormServiceItem", {}).get("label", {}).get("description")
            add(f"- {sid}" + (f" — {desc}" if desc else ""))

    attrs = data.get("attributes", [])
    if attrs:
        add("\n### Attributes\n")
        for a in attrs:
            add(f"- {fmt_attribute(a)}")

    # ---- Photos ----
    media = data.get("media_counts") or {}
    if any(v is not None for v in media.values()):
        add("\n## Photos & Media\n")
        if media.get("owner") is not None:
            add(f"- **Owner-uploaded photos/videos:** {media['owner']}")
        if media.get("customer") is not None:
            add(f"- **Customer-uploaded photos/videos:** {media['customer']}")

    # ---- Performance ----
    series = data.get("performance") or {}
    if series:
        add("\n## Performance\n")
        add(f"_Date range: {data['performance_range']}_\n")
        add("| Metric | Total |")
        add("|---|---|")
        imp_total = 0
        for metric in DAILY_METRICS:
            points = series.get(metric, [])
            total = sum_series(points)
            if metric.startswith("BUSINESS_IMPRESSIONS"):
                imp_total += total
            if points:
                add(f"| {METRIC_LABELS.get(metric, metric)} | {total:,} |")
        add(f"| **Total Impressions (all surfaces)** | **{imp_total:,}** |")

        rollup = monthly_rollup(series)
        months = sorted({m for v in rollup.values() for m in v})
        if len(months) > 1:
            add("\n### Monthly Breakdown\n")
            add("| Metric | " + " | ".join(months) + " |")
            add("|---" * (len(months) + 1) + "|")
            for metric in DAILY_METRICS:
                if metric not in rollup or not series.get(metric):
                    continue
                vals = " | ".join(f"{rollup[metric].get(m, 0):,}" for m in months)
                add(f"| {METRIC_LABELS.get(metric, metric)} | {vals} |")
        add("\n_Daily values for every metric are in data.json._")
    elif data.get("performance_error"):
        add("\n## Performance\n")
        add(f"_Not available: {data['performance_error']}_")

    kws = data.get("search_keywords") or []
    if kws:
        add("\n### Top Search Keywords\n")
        add("_How people found this profile in Google Search/Maps "
            "(impressions over the selected months; \"<15\" means Google "
            "reported fewer than 15)._\n")
        add("| Keyword | Impressions |")
        add("|---|---|")
        for k in kws[:100]:
            add(f"| {k['keyword']} | {k['impressions']} |")

    # ---- Reviews ----
    reviews = data.get("reviews") or []
    summary = data.get("review_summary") or {}
    add("\n## Reviews\n")
    if summary.get("averageRating") is not None:
        add(f"- **Average rating:** {summary['averageRating']}")
    if summary.get("totalReviewCount") is not None:
        add(f"- **Total reviews:** {summary['totalReviewCount']}")
    if reviews:
        dist = Counter(STAR_MAP.get(r.get("starRating"), 0) for r in reviews)
        total = summary.get("totalReviewCount")
        note = (f" _(based on the {len(reviews)} reviews in this export)_"
                if total and str(total) != str(len(reviews)) else "")
        add("- **Rating distribution:** " +
            ", ".join(f"{s}★: {dist.get(s, 0)}" for s in range(5, 0, -1)) + note)
        replied = sum(1 for r in reviews if r.get("reviewReply"))
        add(f"- **Reviews with owner reply:** {replied} of {len(reviews)}")
        add("\n### All Reviews (newest first)\n")
        for r in reviews:
            stars = STAR_MAP.get(r.get("starRating"), "?")
            name = (r.get("reviewer") or {}).get("displayName", "Anonymous")
            add(f"**{name}** — {stars}★ — {review_date(r)}")
            comment = (r.get("comment") or "").strip()
            add(f"> {comment}" if comment else "> _(rating only, no text)_")
            reply = r.get("reviewReply") or {}
            if reply.get("comment"):
                rdate = short_date(reply.get("updateTime"))
                add(f"\n> **Owner reply ({rdate}):** {reply['comment'].strip()}")
            add("")

    # ---- Q&A ----
    qas = data.get("qanda") or []
    if qas:
        add("\n## Questions & Answers\n")
        for q in qas:
            author = (q.get("author") or {}).get("displayName", "Anonymous")
            add(f"**Q ({author}):** {q.get('text', '').strip()}")
            for ans in q.get("topAnswers", []):
                a_author = (ans.get("author") or {}).get("displayName", "Anonymous")
                add(f"> **A ({a_author}):** {ans.get('text', '').strip()}")
            add("")

    return "\n".join(out) + "\n"


def format_open_date(loc):
    d = (loc.get("openInfo") or {}).get("openingDate")
    if not d:
        return None
    return f"{d.get('year', '?')}-{d.get('month', 1):02d}-{d.get('day', 1):02d}"


def write_reviews_csv(path, reviews):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["User", "Rating", "Date", "Review", "Owner Reply", "Reply Date"])
        for r in reviews:
            reply = r.get("reviewReply") or {}
            w.writerow([
                (r.get("reviewer") or {}).get("displayName", ""),
                STAR_MAP.get(r.get("starRating"), ""),
                review_date(r),
                (r.get("comment") or "").strip(),
                (reply.get("comment") or "").strip(),
                short_date(reply.get("updateTime")),
            ])


# --------------------------------------------------------------------------
# Pleper HTML converter (offline mode)
# --------------------------------------------------------------------------

def parse_pleper_html(path):
    """Convert a Pleper 'Export' HTML page into the same report format.

    Note: Pleper exports don't include performance metrics — use the API
    mode for those.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(Path(path).read_text(encoding="utf-8"), "html.parser")
    tables = soup.find_all("table")
    if not tables:
        sys.exit("ERROR: no tables found in that HTML file.")

    def table_rows(table):
        headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
        rows = []
        body = table.find("tbody") or table
        for tr in body.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if cells:
                rows.append(dict(zip(headers, cells)))
        return rows

    profile = table_rows(tables[0])
    profile = profile[0] if profile else {}
    reviews_raw = table_rows(tables[1]) if len(tables) > 1 else []

    reviews = []
    for r in reviews_raw:
        rating = r.get("Rating", "")
        reviews.append({
            "reviewer": {"displayName": r.get("User", "")},
            "starRating": {v: k for k, v in STAR_MAP.items()}.get(
                int(rating) if rating.isdigit() else 0, rating),
            "comment": r.get("Review Content", ""),
            "createTime": r.get("Date") or r.get("Time Text", ""),
            "reviewReply": {
                "comment": r.get("Response from owner", ""),
                "updateTime": r.get("Response from owner time", ""),
            } if r.get("Response from owner") else None,
        })

    cats = {"primaryCategory": {"displayName": profile.get("Primary Category")},
            "additionalCategories": [
                {"displayName": profile.get(f"Category {i}")}
                for i in range(2, 9) if profile.get(f"Category {i}")
            ]}
    location = {
        "title": profile.get("Business Name"),
        "storefrontAddress": {"addressLines": [profile.get("Address", "")]},
        "phoneNumbers": {"primaryPhone": profile.get("Phone Number")},
        "websiteUri": profile.get("Website"),
        "categories": cats,
        "profile": {"description": profile.get("Description")},
        "metadata": {"placeId": profile.get("Place ID"),
                     "mapsUri": profile.get("Maps Link")},
        "latlng": {"latitude": profile.get("Latitude"),
                   "longitude": profile.get("Longitude")},
    }
    return {
        "export_date": date.today().isoformat(),
        "source": f"Pleper HTML export ({Path(path).name})",
        "business_name": profile.get("Business Name"),
        "location": location,
        "profile_raw": profile,
        "reviews": reviews,
        "review_summary": {
            "averageRating": profile.get("Rating"),
            "totalReviewCount": profile.get("Reviews"),
        },
        "performance_error": "Pleper exports don't include performance data; "
                             "run the API mode for impressions/calls/clicks.",
    }


# --------------------------------------------------------------------------
# Interactive pickers
# --------------------------------------------------------------------------

def pick(items, label_fn, what):
    if len(items) == 1:
        print(f"  Using the only {what}: {label_fn(items[0])}")
        return items[0]
    print(f"\nSelect a {what}:")
    for i, item in enumerate(items, 1):
        print(f"  {i}. {label_fn(item)}")
    while True:
        choice = input(f"Enter number (1-{len(items)}): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(items):
            return items[int(choice) - 1]


def find_location(accounts, creds, query):
    """Search all accounts for a location whose title matches `query`."""
    query_l = (query or "").lower()
    matches = []
    for acct in accounts:
        for loc in list_locations(creds, acct["name"]):
            label = f"{loc.get('title', '')} — {fmt_address(loc.get('storefrontAddress'))}"
            entry = (acct, loc, label)
            if not query_l or query_l in label.lower():
                matches.append(entry)
    return matches


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def run_api_export(args):
    creds = get_credentials()
    print("Signed in. Fetching accounts...")
    accounts = list_accounts(creds)
    if not accounts:
        sys.exit("No Business Profile accounts found for this Google login.")

    matches = find_location(accounts, creds, args.location)
    if not matches:
        sys.exit(f"No locations matched '{args.location}'.")
    account, location_stub, _ = pick(matches, lambda m: m[2], "location") \
        if len(matches) > 1 else matches[0]

    location_name = location_stub["name"]          # "locations/123..."
    account_name = account["name"]                 # "accounts/456..."
    title = location_stub.get("title", "business")
    print(f"\nExporting: {title}")

    # Date range for performance
    if args.start and args.end:
        start = datetime.strptime(args.start, "%Y-%m-%d").date()
        end = datetime.strptime(args.end, "%Y-%m-%d").date()
    else:
        # Performance data lags ~3 days, so end the range slightly in the past
        end = date.today() - timedelta(days=3)
        start = end - timedelta(days=args.days - 1)

    data = {
        "export_date": date.today().isoformat(),
        "source": "Google Business Profile APIs",
        "account": account_name,
        "location_name": location_name,
        "performance_range": f"{start} to {end}",
    }

    print("  Fetching business info...")
    data["location"] = get_location_detail(creds, location_name)
    print("  Fetching attributes...")
    data["attributes"] = get_attributes(creds, location_name)

    print("  Fetching reviews (all pages)...")
    try:
        data["reviews"], data["review_summary"] = get_reviews(
            creds, account_name, location_name)
        print(f"    {len(data['reviews'])} reviews fetched.")
    except ApiError as e:
        print(f"    Reviews unavailable (HTTP {e.status}).")
        data["reviews"], data["review_summary"] = [], {}

    print("  Fetching media counts...")
    data["media_counts"] = get_media_counts(creds, account_name, location_name)

    print(f"  Fetching performance ({start} → {end})...")
    try:
        data["performance"] = get_performance(creds, location_name, start, end)
    except ApiError as e:
        print(f"    Performance unavailable (HTTP {e.status}).")
        data["performance_error"] = f"HTTP {e.status} from Performance API"

    print("  Fetching top search keywords...")
    try:
        data["search_keywords"] = get_search_keywords(creds, location_name, start, end)
    except ApiError:
        data["search_keywords"] = []

    print("  Fetching Q&A...")
    data["qanda"] = get_qanda(creds, location_name)

    write_outputs(data, title)


def run_html_convert(args):
    data = parse_pleper_html(args.from_html)
    write_outputs(data, data.get("business_name") or "business")


def write_outputs(data, title):
    out_dir = EXPORT_ROOT / f"{slugify(title)}-{data['export_date']}"
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "data.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "report.md").write_text(build_report(data), encoding="utf-8")
    if data.get("reviews"):
        write_reviews_csv(out_dir / "reviews.csv", data["reviews"])

    print(f"\nDone. Export written to: {out_dir}")
    print(f"  report.md   <- paste this file into Claude / ChatGPT")
    print(f"  data.json   <- full raw data")
    if data.get("reviews"):
        print(f"  reviews.csv <- all reviews as a spreadsheet")


def main():
    p = argparse.ArgumentParser(description="Export everything from a Google Business Profile in one shot.")
    p.add_argument("--location", help="Name (or part of it) of the location to export; skips the picker")
    p.add_argument("--days", type=int, default=30, help="Performance lookback in days (default 30)")
    p.add_argument("--start", help="Performance range start, YYYY-MM-DD (use with --end)")
    p.add_argument("--end", help="Performance range end, YYYY-MM-DD (use with --start)")
    p.add_argument("--from-html", help="Convert a Pleper export HTML file instead of calling the API")
    args = p.parse_args()

    if bool(args.start) != bool(args.end):
        p.error("--start and --end must be used together")

    if args.from_html:
        run_html_convert(args)
    else:
        run_api_export(args)


if __name__ == "__main__":
    main()
