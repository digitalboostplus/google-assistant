# Morning Routine Directive

## Trigger
- User starts their day (manual) OR Modal cron at 8 AM CST

## Goal
Full inbox triage + comprehensive morning briefing delivered as a Gmail draft.

## Steps

1. **Run Smart Triage** (5 min)
   ```bash
   python execution/smart_triage.py --hours 12 --use-ai
   ```
   - Produces prioritized email list with composite scores
   - Identifies urgent actions, VIP emails, meetings

2. **Check Follow-ups** (2 min)
   ```bash
   python execution/followup_tracker.py --scan --days 14 --draft-nudges
   ```
   - Identifies sent emails awaiting reply
   - Generates nudge drafts for overdue items

3. **Check Deadlines** (1 min)
   ```bash
   python execution/proactive_assistant.py --deadlines --vip-check
   ```
   - Scans for deadlines within 24 hours
   - Creates reminder drafts
   - Flags VIP emails from overnight

4. **Generate Morning Briefing** (2 min)
   ```bash
   python execution/daily_briefing.py --type morning --api-key $GEMINI_API_KEY
   ```
   - Pulls from all intelligence sources
   - Creates Gmail draft with structured briefing

## Output
- Gmail draft: "Morning Briefing — YYYY-MM-DD"
- Follow-up nudge drafts (if any overdue)
- Deadline reminder drafts (if any within 24h)

## Edge Cases
- If no emails found: briefing still runs with follow-up/deadline sections
- If Gemini API fails: raw data sections sent without AI polish
- If OAuth token expired: script handles refresh automatically

## Error Handling
- Each step runs independently; failure in one doesn't block others
- All errors logged to activity_log.jsonl
- If all steps fail, send a minimal "System needs attention" draft
