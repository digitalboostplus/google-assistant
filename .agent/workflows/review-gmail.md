---
description: Review Gmail emails from the last 24 hours — summarize, categorize, prioritize, and extract action items
---

# Review Gmail

Connects to your Google Workspace Gmail account, fetches recent emails, and produces a categorized report with priority scoring and extracted action items. Output is shown in the console and saved as a markdown file.

## Prerequisites

// turbo
1. Install the required Python packages:
```bash
pip install google-auth-oauthlib google-api-python-client
```

2. **Google Cloud Setup** (one-time):
   - Go to [Google Cloud Console](https://console.cloud.google.com/)
   - Create a project (or select existing)
   - Search for **Gmail API** and **enable** it
   - Go to **Credentials** → **Create Credentials** → **OAuth 2.0 Client ID**
   - Choose **Desktop app** as application type
   - Download the JSON file and save it as `execution/credentials.json`

3. **First run**: The script will open a browser window for OAuth consent. Authorize with your Google Workspace account. A `token.json` will be cached so you won't need to re-authorize each time.

> **Note:** The script only requests **read-only** access (`gmail.readonly`). It will never modify, delete, or send emails.

## Usage

4. Ask the user what they want to review. Confirm:
   - **Hours** — How far back to look (default: 24)
   - **Max emails** — How many to fetch (default: 50)
   - **Labels** — Any specific Gmail labels to filter (default: all)
   - **Output directory** — Where to save the report (default: `.tmp/gmail-review/`)

5. Run the review script:
```bash
python execution/review_gmail.py --hours <N> --max-results <N> [--labels <LABELS>] [--output-dir <DIR>] [--no-color]
```

### Examples
```bash
# Default — review last 24 hours
python execution/review_gmail.py

# Workday review — last 8 hours
python execution/review_gmail.py --hours 8

# Fetch more emails
python execution/review_gmail.py --max-results 100

# Only INBOX (skip promotions, social tabs)
python execution/review_gmail.py --labels INBOX

# Custom output location
python execution/review_gmail.py --output-dir ./reports

# No color (for piping or plain terminals)
python execution/review_gmail.py --no-color
```

## Output

6. The script produces two outputs:

### Console Output
- Summary stats: total, unread, count per category
- Emails grouped by category with priority bars
- Action items listed per email and in a combined summary

### Markdown Report
Saved to `.tmp/gmail-review/report-YYYY-MM-DD.md`:
```
.tmp/gmail-review/
└── report-2026-02-12.md
```

The report contains:
- **Executive Summary** — totals table with counts per category
- **All Emails Table** — sortable overview with priority, category, sender, subject, time
- **Category Sections** — emails grouped by category with snippets and action items
- **Action Items Summary** — combined table of all extracted actions

## Email Categories

| Category | Icon | Detection Logic |
|----------|------|-----------------|
| Urgent / Action Required | 🔴 | Subject contains urgency keywords; Gmail IMPORTANT flag |
| Needs Response | 🟡 | Contains question marks, "please reply", "let me know", etc. |
| FYI / Informational | 🟢 | Newsletters, CC'd emails, no direct questions |
| Marketing / Promotions | 📢 | Gmail CATEGORY_PROMOTIONS label; "unsubscribe" in body |
| Automated / System | 🤖 | noreply senders; Gmail CATEGORY_UPDATES label |

## Priority Scoring (1–5)

| Factor | Score |
|--------|-------|
| Gmail marks as IMPORTANT | +2 |
| Starred | +1 |
| Subject has urgency keywords | +1 |
| Category is Urgent | +1 |
| Category is Promotional/Automated | −1 |

## Parameters Reference

| Parameter | Flag | Default | Description |
|-----------|------|---------|-------------|
| Hours | `--hours` | 24 | How many hours back to fetch |
| Max results | `--max-results` | 50 | Maximum emails to retrieve |
| Output dir | `--output-dir` | `.tmp/gmail-review/` | Where to save the markdown report |
| No color | `--no-color` | off | Disable ANSI colors in console output |
| Credentials | `--credentials` | `execution/credentials.json` | Path to OAuth credentials file |
| Labels | `--labels` | all | Comma-separated Gmail labels to filter |

## After Review

7. Report the results to the user:
   - How many emails were found and their breakdown
   - Highlight any urgent or action-required emails
   - List the extracted action items
   - Where the markdown report was saved

## Troubleshooting

- **"credentials.json not found"** → Complete the Google Cloud Setup in step 2
- **"Token has been expired or revoked"** → Delete `execution/token.json` and re-run to re-authenticate
- **"Missing dependencies"** → Run `pip install google-auth-oauthlib google-api-python-client`
- **No emails found** → Try increasing `--hours` or check if `--labels` is filtering too aggressively
- **403 Forbidden** → Gmail API may not be enabled. Go to Google Cloud Console → APIs & Services → Enable Gmail API
- **Unicode issues on Windows** → Set `$env:PYTHONIOENCODING='utf-8'` before running
