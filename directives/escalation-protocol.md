# Escalation Protocol Directive

## Trigger
- VIP email detected with urgent topic
- Deadline within 24 hours
- Client email with no response after threshold

## Goal
Ensure high-priority items get immediate attention through proactive drafting, alerting, and briefing inclusion.

## Escalation Tiers

### Tier 1: Standard Priority
- **Trigger**: Regular email needing response
- **Action**: Normal draft creation, included in next briefing
- **Timeline**: Process in next 10-minute cycle

### Tier 2: High Priority
- **Trigger**: VIP sender with `requires_your_input=true`
- **Actions**:
  1. Create AI draft immediately
  2. Log as high-priority activity
  3. Include prominently in next briefing
- **Timeline**: Process immediately when detected

### Tier 3: Critical
- **Trigger**: Client-critical follow-up overdue OR deadline within 4 hours
- **Actions**:
  1. Create AI draft with "[URGENT]" in draft subject
  2. Log VIP Alert
  3. Include as first item in briefing
  4. Generate nudge draft if follow-up
- **Timeline**: Immediate processing

## VIP Detection Criteria
Contact is VIP if 2+ of:
- Reply rate > 50% (user replies to them often)
- Weekly+ communication frequency
- 10+ emails sent to them
- Starred emails from them
- Relationship type = "client"

## Deadline Escalation Timeline
- **>24h**: Included in morning briefing
- **<24h**: Reminder draft created
- **<4h**: Marked critical, included as Tier 3
- **Overdue**: Alert in activity log, included in every briefing until resolved

## Scripts Involved
```bash
# VIP check (every 10 min, part of real-time processing)
python execution/proactive_assistant.py --vip-check

# Deadline check (every 2 hours)
python execution/proactive_assistant.py --deadlines

# Follow-up tracker (every 4 hours)
python execution/followup_tracker.py --scan --days 14 --draft-nudges
```

## Data Dependencies
- `contacts.json` — VIP detection, relationship info
- `deadlines.json` — deadline tracking
- `followups.json` — follow-up state
- `sender_scores.json` — adaptive importance
