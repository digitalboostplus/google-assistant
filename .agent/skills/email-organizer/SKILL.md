---
name: email-organizer
description: Gmail inbox organizer with auditing, label taxonomy, and rule-based labeling.
---

# email-organizer

Audits Gmail inbox patterns, proposes a label taxonomy, and applies labels to emails using a configurable rules engine. Supports dry-run previews, batch labeling, and external rule customization via JSON.

## Prerequisites

1. Python 3.11+ with dependencies:
```sh
pip install google-auth-oauthlib google-api-python-client
```

2. Gmail API credentials at `execution/credentials.json`:
   - Enable Gmail API at https://console.cloud.google.com/
   - Create OAuth 2.0 Client ID (Desktop app)
   - Download JSON as `credentials.json`

3. If upgrading from read-only scope, delete `execution/token.json` and re-authorize.

---

## Workflow

### Phase 1: Audit — Analyze email patterns

```sh
python execution/organize_gmail.py --audit --since 2026-01-01
```

Generates a markdown report at `.tmp/gmail-organize/audit-YYYY-MM-DD.md` with:
- Top senders and domains
- Proposed label distribution (how many emails match each rule)
- Unmatched emails that need new rules

Review the audit report before organizing.

### Phase 2: Dry Run — Preview label changes

```sh
python execution/organize_gmail.py --organize --dry-run --since 2026-01-01
```

Shows what labels would be created and how many emails would be tagged. No changes are made.

### Phase 3: Organize — Apply labels

```sh
python execution/organize_gmail.py --organize --since 2026-01-01
```

Creates Gmail labels and applies them to matching emails via batch API.

### Full run (audit + organize + cleanup)

```sh
python execution/organize_gmail.py --audit --organize --delete-unused --since 2026-01-01
```

---

## CLI Options Reference

| Flag | Description | Default |
|------|-------------|---------|
| `--audit` | Run Phase 1: analyze emails and generate report | — |
| `--organize` | Run Phase 2: create labels and apply them | — |
| `--dry-run` | Preview changes without modifying anything | off |
| `--delete-unused` | Delete custom labels with 0 matching emails | off |
| `--since YYYY-MM-DD` | Start date for email fetch | `2026-01-01` |
| `--max-results N` | Max emails per API page | `500` |
| `--rules PATH` | Path to custom rules JSON file | auto-discovers `rules.json` |
| `--credentials PATH` | Path to OAuth credentials.json | `execution/credentials.json` |
| `--output-dir DIR` | Output directory for audit reports | `.tmp/gmail-organize` |
| `--no-color` | Disable colored console output | off |

---

## Rules Reference

Rules live in `.agent/skills/email-organizer/data/rules.json`. Each rule is a JSON object with these fields:

| Field | Type | Logic | Description |
|-------|------|-------|-------------|
| `label` | string | **required** | Gmail label to apply (use `/` for nesting, e.g. `Dev/GitHub`) |
| `from_contains` | string[] | OR | Substrings to match in the From header |
| `from_domain` | string[] | OR | Sender domains to match |
| `subject_contains` | string[] | OR | Substrings to match in the Subject line |
| `subject_not` | string[] | exclude | Substrings that **disqualify** the match |
| `has_label` | string[] | OR | Gmail label IDs that must already be present |
| `body_contains` | string[] | OR | Substrings to match in the email snippet/body |

### Matching logic

- Rules are evaluated **in order**; an email can receive **multiple labels**.
- Within a rule, all present conditions must be satisfied (AND logic across fields).
- Within a field's array, any match is sufficient (OR logic within a field).
- `from_contains` and `from_domain` are treated as OR with each other when both are present.
- `subject_not` is an exclusion filter — if any substring matches, the rule is skipped.
- A rule must have at least one positive condition (`from_contains`, `from_domain`, `subject_contains`, `has_label`, or `body_contains`).

---

## How to Customize Rules

### Edit the JSON file

Open `.agent/skills/email-organizer/data/rules.json` and add/remove/modify rules:

```json
{
  "label": "Finance/Invoices",
  "from_domain": ["quickbooks.com", "freshbooks.com"],
  "subject_contains": ["invoice", "payment"]
}
```

### Use a custom rules file

Pass any JSON file with `--rules`:

```sh
python execution/organize_gmail.py --audit --rules path/to/my-rules.json --since 2026-01-01
```

### Fallback behavior

If the rules file is not found (or `--rules` is not specified and auto-discovery fails), the script falls back to built-in rules hardcoded in the Python script.

---

## Label Taxonomy Overview

The default 21 rules organize emails into these nested categories:

| Category | Labels |
|----------|--------|
| **Referee365/** | Documents, Marketing |
| **KSOA/** | Form Submissions, Client Comms, Notifications |
| **Business/** | DigitalBoost, HighLevel |
| **Dev/** | Stripe, GitHub, Google Cloud, Platform |
| **Learning/** | AI & Tech, Marketing, Business, Courses |
| **Tools/** | Product Updates |
| **Purchases/** | Receipts |
| **Accounts/** | Billing |
| **Travel/** | Rental Cars |
| **HR/** | Benefits |
| **Real Estate** | *(top-level)* |

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| **Scope error / insufficient permissions** | Delete `execution/token.json` and re-run to re-authorize with modify+labels scope |
| **credentials.json not found** | See Prerequisites — download OAuth credentials from Google Cloud Console |
| **Rate limit errors** | Built-in rate limiting is included; reduce `--max-results` if hitting limits |
| **Rules not loading** | Check JSON syntax with `python -c "import json; json.load(open('path/to/rules.json'))"` |
| **Unicode errors on Windows** | Set `$env:PYTHONIOENCODING='utf-8'` in PowerShell before running |
| **No emails matched** | Run `--audit` first to review unmatched emails, then add rules for frequent patterns |
