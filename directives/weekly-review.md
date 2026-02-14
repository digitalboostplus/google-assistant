# Weekly Review Directive

## Trigger
- Modal cron: Sunday 4 AM UTC (10 PM CST Saturday)

## Goal
Comprehensive system maintenance: rebuild intelligence, generate reports, refine rules.

## Steps

### 1. Rebuild Contact Intelligence (10 min)
```bash
python execution/contact_intelligence.py --build --since 6-months-ago
```
- Scan sent + received emails
- Rebuild importance scores
- Re-detect VIPs
- Enrich with AI (relationship, projects, topics)

### 2. Collect Weekly Analytics (5 min)
```bash
python execution/email_analytics.py --report --period weekly
```
- Generate weekly trends report
- Compare this week vs last week
- Calculate engagement metrics

### 3. Refresh Style Database (5 min)
```bash
python execution/extract_email_style.py --since 3-months-ago
```
- Rebuild writing style profile from recent sent emails
- Update greetings, sign-offs, tone detection

### 4. Attachment Catalog (5 min)
```bash
python execution/attachment_intel.py --scan --days 30
```
- Catalog new attachments
- Extract text from PDFs/DOCX

### 5. Learning Engine Report (2 min)
```bash
python execution/learning_engine.py --report
```
- Draft approval rates
- Sender score adjustments
- Behavioral patterns

### 6. Generate Weekly Report
```bash
python execution/daily_briefing.py --type evening --api-key $GEMINI_API_KEY
```
- Comprehensive weekly summary
- Include analytics, learning progress, contact changes

## Output
- Updated contacts.json
- Updated email_style_db.json
- Updated analytics snapshots
- Weekly report Gmail draft

## Maintenance
- Prune thread_state.json: remove entries older than 30 days
- Prune draft_tracker.jsonl: keep last 500 entries
- Prune followups.json: remove closed entries older than 30 days
