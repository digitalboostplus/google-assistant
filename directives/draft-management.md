# Draft Management Directive

## Trigger
- Modal cron: every 30 minutes (learning engine)
- Manual review cycle

## Goal
Track AI draft outcomes, learn from user behavior, and improve draft quality over time.

## Feedback Loop

### 1. Check Draft Outcomes (every 30 min)
```bash
python execution/learning_engine.py --check-drafts
```
- Cross-reference drafts.list() with sent messages
- Detect: sent as-is, edited then sent, deleted/ignored
- Log outcomes to draft_tracker.jsonl

### 2. Update Sender Scores (every 30 min)
```bash
python execution/learning_engine.py --update-scores
```
- Boost sender score when user:
  - Replies quickly (+3)
  - Sends AI draft as-is (+5)
  - Edits and sends AI draft (+2)
- Decrease sender score when user:
  - Deletes AI draft (-3)
  - Ignores email >48h (-1)

### 3. Quality Metrics
Track these metrics weekly:
- **Sent rate**: % of AI drafts that get sent (target: >60%)
- **As-is rate**: % sent without editing (target: >30%)
- **Delete rate**: % deleted (target: <20%)

### 4. Improvement Actions
Based on metrics:
- High delete rate for a sender → stop auto-drafting for that sender
- High edit rate → review style matching for that category
- Low sent rate overall → review prompt engineering
- High as-is rate → system is well-calibrated

## Data Files
- `draft_tracker.jsonl` — append-only log of all draft events
- `sender_scores.json` — per-sender adaptive scores

## Edge Cases
- Draft deleted before we check → counts as "deleted"
- User creates manual draft in same thread → don't count as our draft
- Multiple drafts for same thread → track each independently
