# Real-Time Email Processing Directive

## Trigger
- Modal cron: every 10 minutes

## Goal
Process new emails as they arrive: triage, label, draft responses if needed, log activity.

## Pipeline (per 10-minute window)

### 1. Organize (Label)
```bash
python execution/organize_gmail.py --organize --since "newer_than:10m"
```
- Apply label rules to new emails
- Log label applications

### 2. Cleanup (Archive + Unsubscribe Scan)
```bash
python execution/cleanup_gmail.py --archive --days 90 --unsubscribe --dry-run
```
- Archive emails older than 90 days
- Scan for new mailing lists (report only, no auto-unsub)

### 3. Draft Responses
```bash
python execution/draft_responses.py --query "in:inbox is:unread newer_than:10m -in:sent -in:draft"
```
- Filter to emails needing response
- Generate AI drafts with style matching
- Mark as read after drafting

### 4. Thread Analysis
```bash
python execution/thread_analyzer.py --analyze --hours 1
```
- Update thread states for recently active threads
- Detect ball-in-your-court situations

## Concurrency
- Steps 1-4 run sequentially in a single Modal function
- Each step is idempotent (safe to re-run)

## Rate Limits
- Gmail API: stay under 250 quota units per user per second
- Gemini API: 1 second delay between calls
- Max 50 emails processed per 10-minute window

## Error Handling
- API rate limits: exponential backoff (built into scripts)
- Network failures: log error, skip to next step
- Token refresh: handled by authenticate() in gmail_utils.py
