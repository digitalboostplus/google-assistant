---
description: Organize Gmail inbox — audit email patterns and apply labels
---

# Organize Gmail Inbox

This workflow audits your Gmail inbox and organizes it with a smart label taxonomy.

## Prerequisites

// turbo-all
1. Ensure Python dependencies are installed:
```sh
pip install google-auth-oauthlib google-api-python-client
```
2. Gmail API credentials must exist at `execution/credentials.json`
   - Enable Gmail API at https://console.cloud.google.com/
   - Create OAuth 2.0 Client ID (Desktop app)
   - Download the JSON as `credentials.json`

## Usage

### Phase 1: Audit — Analyze email patterns
```sh
python execution/organize_gmail.py --audit --since 2026-01-01
```
This generates a report at `.tmp/gmail-organize/audit-YYYY-MM-DD.md` showing:
- Top senders and domains
- Proposed label distribution
- Unmatched emails

### Phase 2: Organize — Dry Run (preview changes)
```sh
python execution/organize_gmail.py --organize --dry-run --since 2026-01-01
```

### Phase 3: Organize — Apply Labels
```sh
python execution/organize_gmail.py --organize --since 2026-01-01
```

### Full run (audit + organize + cleanup)
```sh
python execution/organize_gmail.py --audit --organize --delete-unused --since 2026-01-01
```

## Options

| Flag | Description |
|------|-------------|
| `--audit` | Run Phase 1: analyze emails and generate report |
| `--organize` | Run Phase 2: create labels and apply them |
| `--dry-run` | Preview changes without modifying anything |
| `--delete-unused` | Delete custom labels with 0 matching emails |
| `--since YYYY-MM-DD` | Start date (default: 2026-01-01) |
| `--rules PATH` | Path to custom rules JSON file (default: auto-discovers `rules.json`) |
| `--no-color` | Disable colored console output |

## Label Taxonomy

Labels are organized into nested categories:

- **Referee365/** — Documents, Marketing
- **KSOA/** — Form Submissions, Client Comms, Notifications
- **Business/** — DigitalBoost, HighLevel
- **Dev/** — Stripe, GitHub, Google Cloud, Platform
- **Learning/** — AI & Tech, Marketing, Business, Courses
- **Tools/** — Product Updates
- **Purchases/** — Receipts
- **Accounts/** — Billing
- **Travel/** — Rental Cars
- **HR/** — Benefits
- **Real Estate**

## Customizing Rules

Rules are stored in `.agent/skills/email-organizer/data/rules.json`. Edit the JSON file directly, or pass a custom file with `--rules`:

```sh
python execution/organize_gmail.py --audit --rules path/to/my-rules.json --since 2026-01-01
```

If the JSON file is not found, the script falls back to built-in rules in the Python source.

Each rule supports:
- `from_contains` — match sender name substrings
- `from_domain` — match sender email domain
- `subject_contains` — match subject line substrings
- `subject_not` — exclude subjects matching these
- `body_contains` — match email snippet text

For full field definitions and matching logic, see `.agent/skills/email-organizer/SKILL.md`.

## Troubleshooting

- **Scope error**: Delete `execution/token.json` and re-run to re-authorize
- **No credentials**: See Prerequisites above for Google Cloud setup
- **Rate limits**: The script includes built-in rate limiting
