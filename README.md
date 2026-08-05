# GBP Data Extractor

A light, one-shot exporter for any Google Business Profile you manage.

Run one command and get **everything about the profile in a single file** —
ready to paste into Claude, ChatGPT, or any LLM when you're writing monthly
touch reports or client progress reports:

- **Business info** — name, address, phone, website, description, primary +
  additional categories, hours, service area, services, attributes, labels,
  status, lat/lng, Place ID, Maps link
- **All reviews** — every review with star rating, date, full text, and the
  owner's reply (not just the first page)
- **Photo counts** — owner-uploaded vs customer-uploaded media
- **Performance** — impressions (Search/Maps, mobile/desktop), calls, website
  clicks, direction requests, messages, bookings — over **any date range you
  choose** (default: last 30 days), with monthly breakdown
- **Top search keywords** — what people searched to find the profile
- **Q&A** — questions and answers on the profile

### Output

Each run creates `exports/<business>-<date>/` containing:

| File | What it is |
|---|---|
| `report.md` | **One LLM-ready Markdown file** — paste the whole thing into Claude/ChatGPT |
| `data.json` | Full raw data, including daily performance time series |
| `reviews.csv` | All reviews as a spreadsheet |

---

## Why the API (and not scraping)?

Performance data (impressions, calls, clicks, direction requests) is **only
available to the profile's owner/manager through Google's official Business
Profile Performance API**. It's not on the public Maps page, so no scraper or
screenshot tool can get it. Since you manage these profiles for clients, the
API gives you everything in one authenticated pull — reliably, and without
breaking every time Google changes their page layout.

---

## One-time setup (~10 minutes)

### 1. Create a Google Cloud project & enable the APIs

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → create a
   project (e.g. `gbp-exporter`).
2. Enable these APIs (APIs & Services → Library, search each one):
   - **My Business Account Management API**
   - **My Business Business Information API**
   - **Business Profile Performance API**
   - **Google My Business API** (legacy — still used for reviews & media)
   - **My Business Q&A API** (optional)

### 2. Request Business Profile API access

Google sets the default quota for these APIs to **zero** until you request
access:

1. Fill out the [Business Profile APIs access request form](https://developers.google.com/my-business/content/prereqs#request-access)
   using the email that owns the Google Cloud project.
2. Approval usually takes a few business days. You'll see your quotas go from
   0 to real numbers in the Cloud Console under each API's "Quotas" page.

### 3. Create OAuth credentials

1. APIs & Services → **OAuth consent screen** → External → fill in the app
   name and your email → add yourself as a test user.
2. APIs & Services → **Credentials** → Create Credentials → **OAuth client
   ID** → Application type: **Desktop app**.
3. Download the JSON and save it as `client_secret.json` in this folder.

### 4. Install dependencies

```bash
pip install -r requirements.txt
```

---

## Usage

```bash
# Interactive: sign in, pick a location, export last 30 days of performance
python gbp_export.py

# Skip the picker by matching part of the business name
python gbp_export.py --location "Final Touch"

# Last 90 days of performance
python gbp_export.py --location "Final Touch" --days 90

# Exact reporting month (perfect for monthly touch reports)
python gbp_export.py --location "Final Touch" --start 2026-07-01 --end 2026-07-31
```

The first run opens a browser window — sign in with the Google account that
manages your clients' profiles. The token is cached in `token.json`, so
subsequent runs don't ask again.

### Bonus: convert a Pleper export

Already have an HTML export from the Pleper Chrome extension? Convert it to
the same LLM-ready format (no API needed — but note Pleper exports don't
contain performance data):

```bash
python gbp_export.py --from-html pleper-export.html
```

---

## Typical monthly-report workflow

```bash
python gbp_export.py --location "Client Name" --start 2026-07-01 --end 2026-07-31
```

Then open `exports/client-name-<date>/report.md`, paste the whole file into
Claude/ChatGPT with a prompt like:

> "Here's this month's full Google Business Profile export for my client.
> Write their monthly progress report: highlight review growth, performance
> trends vs. what you'd expect, and any profile gaps to fix."

Everything the model needs — profile completeness, every review + reply,
performance numbers, top keywords — is in that one file.

---

## Notes & limits

- **Performance data lags ~3 days.** The default range automatically ends 3
  days ago so numbers are complete.
- **Search keywords are monthly.** Google reports them per calendar month;
  very low-volume keywords show as `<15` (a threshold, not an exact count).
- Data-reading like this is a **low-risk, read-only** use of the API — it
  never modifies the profile.
- `client_secret.json`, `token.json`, and `exports/` are gitignored — don't
  commit credentials or client data.
