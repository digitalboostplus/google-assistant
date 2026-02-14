---
description: Draft AI-powered email responses using your personal writing style
---

# Draft Email Responses

Uses Gemini AI + your personal style database to draft responses to inbox emails.

## Prerequisites
- `credentials.json` in `execution/` (Gmail OAuth)
- `email_style_db.json` built by `extract_email_style.py`
- `GEMINI_API_KEY` environment variable set

## Steps

### 1. Set API Key (if not already set)
```powershell
$env:GEMINI_API_KEY = "your-key-here"
```

### 2. Update Style Database (optional — run periodically)
```powershell
python execution/extract_email_style.py --since 2025-08-01
```

### 3. Preview Emails Needing Response
// turbo
```powershell
python execution/draft_responses.py --hours 24 --dry-run
```

### 4. Generate Draft Responses
```powershell
python execution/draft_responses.py --hours 24
```

### 5. Review and Send
Open Gmail → Drafts → Review AI-generated replies → Send or edit as needed.

## Options
| Flag | Default | Description |
|------|---------|-------------|
| `--hours` | 24 | Look back N hours |
| `--model` | gemini-2.0-flash | Gemini model |
| `--api-key` | env var | Gemini API key |
| `--style-db` | auto-detect | Path to style DB JSON |
| `--dry-run` | off | Preview only |
| `--output-dir` | `.tmp/email-drafter` | Report output |

## Output
- Gmail drafts (threaded replies)
- Report at `.tmp/email-drafter/draft-report-YYYY-MM-DD.md`
