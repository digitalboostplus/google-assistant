# Learning Protocol Directive

## Trigger
- Continuous (every 30 min for draft outcomes)
- Weekly (full score recalculation)
- On user behavior signals (reply, archive, star, delete)

## Goal
Systematically learn from user behavior to improve triage accuracy, draft quality, and sender scoring over time.

## Learning Signals

### Positive Signals (increase score/priority)
| Signal | Score Change | Source |
|--------|-------------|--------|
| User replies quickly (<1h) | +3 sender score | Sent email analysis |
| User sends AI draft as-is | +5 sender score | Draft outcome tracking |
| User edits and sends draft | +2 sender score | Draft outcome tracking |
| User stars email | +2 importance | Gmail label detection |
| User labels as Important | +1 importance | Gmail label detection |

### Negative Signals (decrease score/priority)
| Signal | Score Change | Source |
|--------|-------------|--------|
| User deletes AI draft | -3 sender score | Draft outcome tracking |
| User ignores email >48h | -1 sender score | Sent email analysis |
| User archives without reading | -2 importance | Gmail label detection |
| User unsubscribes from sender | -10 sender score | Cleanup detection |

## Score System

### Sender Scores (0-100)
- Start at 50 (neutral)
- Adjust based on signals above
- Decays toward 50 over time (30-day half-life for extreme scores)
- Feeds into composite triage score (25% weight)

### Importance Score (contact_intelligence)
- Computed weekly from behavioral signals
- Weighted formula:
  - Reply rate: 30%
  - Reply speed: 20%
  - Volume (log scale): 15%
  - Recency: 15%
  - Draft approval: 10%
  - Gmail signals: 10%

## Execution Schedule

| Task | Frequency | Script |
|------|-----------|--------|
| Draft outcome check | Every 30 min | `learning_engine.py --check-drafts` |
| Score updates | Every 30 min | `learning_engine.py --update-scores` |
| Pattern aggregation | Weekly | `learning_engine.py --report` |
| Contact rebuild | Weekly | `contact_intelligence.py --build` |
| Full score recalc | Weekly | Part of weekly-review directive |

## Feedback Monitoring
Review these metrics weekly in the briefing:
- Draft approval rate trend (should increase over time)
- Top 5 senders by score change (who's getting more/less important)
- Categories where draft quality is lowest
- Response time trends by hour of day

## Self-Annealing
When a metric degrades:
1. Check if it's a data issue (missing logs, stale contacts)
2. Review the scoring formula weights
3. Check if new email patterns need new rules
4. Update this directive with findings
