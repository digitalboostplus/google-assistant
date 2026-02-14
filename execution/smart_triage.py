#!/usr/bin/env python3
"""
Smart Email Triage
------------------
AI-powered semantic triage with composite priority scoring.
Replaces keyword-based review_gmail.py with context-aware analysis.

Pipeline:
  fetch_emails() → enrich_with_context() → batch_analyze() → composite_score() → report()

Scoring (deterministic given inputs):
  AI priority signal:     40%
  Sender importance:      25%
  Thread state:           15%
  Deadline proximity:     10%
  Gmail native signals:   10%

Categories (8):
  urgent_action, needs_response, meeting_request, fyi_important,
  fyi_low, newsletter, automated, spam
"""

import argparse
import math
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from execution.gmail_utils import (
    authenticate, parse_email_address, extract_sender_name,
    extract_sender_domain, fetch_emails_batch, is_automated_sender,
    Color, NO_COLOR, load_env_key, get_default_paths, load_json,
)
from execution.data_stores import (
    load_contacts, load_thread_states, load_sender_scores,
)

try:
    from execution.analysis_engine import batch_analyze_emails, analyze_email
except ImportError:
    batch_analyze_emails = None
    analyze_email = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TRIAGE_CATEGORIES = [
    "urgent_action",
    "needs_response",
    "meeting_request",
    "fyi_important",
    "fyi_low",
    "newsletter",
    "automated",
    "spam",
]

# Map analysis_engine categories to triage categories
CATEGORY_MAP = {
    "action_required": "urgent_action",
    "meeting_request": "meeting_request",
    "question": "needs_response",
    "FYI": "fyi_important",
    "newsletter": "newsletter",
    "spam": "spam",
    "other": "fyi_low",
}

CATEGORY_DISPLAY = {
    "urgent_action":  {"emoji": "🔴", "label": "Urgent Action Required", "color": "RED"},
    "needs_response": {"emoji": "🟡", "label": "Needs Your Response",    "color": "YELLOW"},
    "meeting_request":{"emoji": "📅", "label": "Meeting Request",        "color": "BLUE"},
    "fyi_important":  {"emoji": "🟢", "label": "FYI — Important",       "color": "GREEN"},
    "fyi_low":        {"emoji": "⚪", "label": "FYI — Low Priority",    "color": "DIM"},
    "newsletter":     {"emoji": "📰", "label": "Newsletter / Learning", "color": "MAGENTA"},
    "automated":      {"emoji": "🤖", "label": "Automated / System",    "color": "CYAN"},
    "spam":           {"emoji": "🚫", "label": "Spam / Junk",           "color": "DIM"},
}

AI_PRIORITY_MAP = {"high": 1.0, "medium": 0.5, "low": 0.2}


# ---------------------------------------------------------------------------
# Context Enrichment
# ---------------------------------------------------------------------------

def enrich_with_context(emails: list, nfs_path: str = None) -> list:
    """Enrich emails with contact intelligence, thread state, and sender scores."""
    contacts_data = load_contacts(nfs_path)
    contacts = contacts_data.get("contacts", {})
    thread_data = load_thread_states(nfs_path)
    threads = thread_data.get("threads", {})
    scores_data = load_sender_scores(nfs_path)
    scores = scores_data.get("scores", {})

    for email in emails:
        _, sender_email = parse_email_address(email.get("from", ""))

        # Contact context
        contact = contacts.get(sender_email, {})
        email["_contact"] = contact
        email["_sender_importance"] = contact.get("importance_score", 30.0)
        email["_is_vip"] = contact.get("is_vip", False)

        # Thread state
        thread_id = email.get("thread_id", "")
        thread = threads.get(thread_id, {})
        email["_thread_state"] = thread.get("state", "NEW")
        email["_thread_message_count"] = thread.get("message_count", 1)

        # Sender score
        sender_score = scores.get(sender_email, {})
        email["_sender_score"] = sender_score.get("score", 50.0)

    return emails


# ---------------------------------------------------------------------------
# Composite Scoring
# ---------------------------------------------------------------------------

def compute_composite_score(email: dict, analysis: dict) -> float:
    """Compute composite priority score (0.0 to 1.0).

    Weights:
      AI priority signal:    40%
      Sender importance:     25%
      Thread state:          15%
      Deadline proximity:    10%
      Gmail native signals:  10%
    """
    # 1. AI priority signal (40%)
    ai_priority = AI_PRIORITY_MAP.get(analysis.get("priority", "low"), 0.2)
    if analysis.get("is_urgent"):
        ai_priority = min(1.0, ai_priority + 0.3)
    if analysis.get("requires_your_input"):
        ai_priority = min(1.0, ai_priority + 0.1)

    # 2. Sender importance (25%) — normalize 0-100 to 0-1
    sender_imp = email.get("_sender_importance", 30.0) / 100.0

    # 3. Thread state (15%)
    thread_state = email.get("_thread_state", "NEW")
    thread_scores = {
        "BALL_IN_YOUR_COURT": 1.0,
        "OVERDUE": 0.9,
        "NEW": 0.5,
        "WAITING_FOR_THEM": 0.2,
        "RESPONDED": 0.1,
        "RESOLVED": 0.0,
    }
    thread_signal = thread_scores.get(thread_state, 0.3)

    # 4. Deadline proximity (10%)
    deadline = analysis.get("deadline_details", {})
    deadline_signal = 0.0
    if deadline.get("has_deadline") and deadline.get("deadline_date", "none") != "none":
        try:
            dl_date = datetime.fromisoformat(deadline["deadline_date"].replace("Z", "+00:00"))
            days_until = (dl_date - datetime.now(timezone.utc)).days
            if days_until <= 0:
                deadline_signal = 1.0
            elif days_until <= 1:
                deadline_signal = 0.9
            elif days_until <= 3:
                deadline_signal = 0.6
            elif days_until <= 7:
                deadline_signal = 0.3
        except (ValueError, TypeError):
            pass

    # 5. Gmail native signals (10%)
    gmail_signal = 0.0
    if email.get("is_starred"):
        gmail_signal += 0.5
    if email.get("is_important"):
        gmail_signal += 0.3
    if email.get("is_unread"):
        gmail_signal += 0.2
    gmail_signal = min(1.0, gmail_signal)

    # Weighted composite
    score = (
        ai_priority * 0.40 +
        sender_imp * 0.25 +
        thread_signal * 0.15 +
        deadline_signal * 0.10 +
        gmail_signal * 0.10
    )

    return round(score, 3)


def classify_triage_category(analysis: dict, email: dict) -> str:
    """Map AI analysis + context into one of 8 triage categories."""
    # Check automated first
    if is_automated_sender(email.get("from", "")):
        return "automated"

    labels = email.get("labels", [])
    if "CATEGORY_PROMOTIONS" in labels:
        return "newsletter"

    ai_cat = analysis.get("category", "other")
    triage_cat = CATEGORY_MAP.get(ai_cat, "fyi_low")

    # Upgrade FYI to urgent if sender is VIP and requires input
    if triage_cat in ("fyi_important", "fyi_low"):
        if email.get("_is_vip") and analysis.get("requires_your_input"):
            triage_cat = "needs_response"
        elif analysis.get("is_urgent"):
            triage_cat = "urgent_action"

    # Upgrade if deadline within 24h
    deadline = analysis.get("deadline_details", {})
    if deadline.get("has_deadline") and deadline.get("deadline_date", "none") != "none":
        try:
            dl_date = datetime.fromisoformat(deadline["deadline_date"].replace("Z", "+00:00"))
            if (dl_date - datetime.now(timezone.utc)).days <= 1:
                if triage_cat not in ("urgent_action",):
                    triage_cat = "urgent_action"
        except (ValueError, TypeError):
            pass

    return triage_cat


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_smart_triage(service, hours: int, api_key: str = None,
                     model_name: str = "gemini-2.0-flash",
                     nfs_path: str = None, use_ai: bool = True,
                     output_dir: str = ".tmp/smart-triage",
                     c=None) -> list:
    """Main smart triage pipeline.

    Returns list of triaged email dicts sorted by composite score descending.
    """
    if c is None:
        c = Color

    # Step 1: Fetch emails
    print(f"\n{c.CYAN}[1/4] Fetching emails (last {hours}h)...{c.RESET}")
    query = f"in:inbox newer_than:{hours}h"
    emails = fetch_emails_batch(service, query, fmt="full", c=c)

    if not emails:
        print(f"  {c.GREEN}No emails found.{c.RESET}")
        return []
    print(f"  {c.GREEN}Found {len(emails)} email(s){c.RESET}")

    # Step 2: Enrich with context
    print(f"\n{c.CYAN}[2/4] Enriching with contact & thread context...{c.RESET}")
    emails = enrich_with_context(emails, nfs_path)
    vip_count = sum(1 for e in emails if e.get("_is_vip"))
    print(f"  {c.GREEN}Enriched ({vip_count} from VIPs){c.RESET}")

    # Step 3: AI analysis (or heuristic fallback)
    print(f"\n{c.CYAN}[3/4] Analyzing emails{' with AI' if use_ai else ' (heuristic)'}...{c.RESET}")

    if use_ai and api_key and batch_analyze_emails:
        analyses = batch_analyze_emails(
            [{"body": e.get("body", ""), "subject": e.get("subject", ""),
              "from": e.get("from", "")} for e in emails],
            api_key, model_name
        )
    else:
        # Heuristic fallback (no API calls)
        analyses = [_heuristic_analysis(e) for e in emails]
    print(f"  {c.GREEN}Analysis complete{c.RESET}")

    # Step 4: Score and categorize
    print(f"\n{c.CYAN}[4/4] Computing composite scores...{c.RESET}")
    triaged = []
    for email, analysis in zip(emails, analyses):
        email["_analysis"] = analysis
        email["_triage_category"] = classify_triage_category(analysis, email)
        email["_composite_score"] = compute_composite_score(email, analysis)
        triaged.append(email)

    # Sort by composite score descending
    triaged.sort(key=lambda e: -e["_composite_score"])

    # Print report
    _print_triage_report(triaged, hours, c)

    # Save markdown report
    _save_triage_report(triaged, hours, output_dir)

    return triaged


def _heuristic_analysis(email: dict) -> dict:
    """Fallback heuristic analysis when AI is not available."""
    subject = email.get("subject", "").lower()
    body = email.get("body", "")[:1000].lower()
    snippet = email.get("snippet", "").lower()
    combined = f"{subject} {body}"

    urgency_kws = ["urgent", "asap", "critical", "deadline", "immediately", "time-sensitive"]
    response_kws = ["please reply", "can you", "let me know", "your thoughts", "feedback?"]
    meeting_kws = ["meeting", "call", "schedule", "available", "calendar"]

    is_urgent = any(kw in combined for kw in urgency_kws)
    needs_resp = any(kw in combined for kw in response_kws) or "?" in snippet
    is_meeting = any(kw in combined for kw in meeting_kws)

    if is_automated_sender(email.get("from", "")):
        cat = "spam"
        priority = "low"
    elif is_urgent:
        cat = "action_required"
        priority = "high"
    elif is_meeting:
        cat = "meeting_request"
        priority = "medium"
    elif needs_resp:
        cat = "question"
        priority = "medium"
    else:
        cat = "FYI"
        priority = "low"

    return {
        "category": cat,
        "priority": priority,
        "is_urgent": is_urgent,
        "summary": email.get("snippet", "")[:100],
        "action_items": [],
        "questions_asked": [],
        "meeting_details": {"is_meeting": is_meeting, "proposed_times": [], "topic": ""},
        "suggested_reply_strategy": "ignore",
        "deadline_details": {"has_deadline": False, "deadline_text": "", "deadline_date": "none", "confidence": 0.0},
        "emotional_tone": "neutral",
        "requires_your_input": needs_resp,
        "followup_urgency": "none",
    }


# ---------------------------------------------------------------------------
# Console Report
# ---------------------------------------------------------------------------

def _print_triage_report(emails: list, hours: int, c):
    """Print colored console triage report."""
    print(f"\n{c.BOLD}{c.UNDERLINE}Smart Triage — Last {hours} Hours{c.RESET}")
    print(f"{c.DIM}Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{c.RESET}\n")

    if not emails:
        print(f"  {c.GREEN}No emails to triage.{c.RESET}")
        return

    # Summary
    cats = {}
    for e in emails:
        cat = e["_triage_category"]
        cats[cat] = cats.get(cat, 0) + 1

    print(f"{c.BOLD}  Summary{c.RESET}")
    print(f"  {'─' * 50}")
    print(f"  Total: {c.BOLD}{len(emails)}{c.RESET}   "
          f"Unread: {sum(1 for e in emails if e.get('is_unread'))}   "
          f"VIP: {sum(1 for e in emails if e.get('_is_vip'))}")
    print()

    for cat_key, info in CATEGORY_DISPLAY.items():
        count = cats.get(cat_key, 0)
        if count > 0:
            color = getattr(c, info["color"], c.RESET)
            print(f"  {info['emoji']}  {color}{info['label']}: {count}{c.RESET}")
    print()

    # Top emails by priority
    print(f"{c.BOLD}  Top Priority Emails{c.RESET}")
    print(f"  {'─' * 60}")
    for email in emails[:15]:
        cat = email["_triage_category"]
        info = CATEGORY_DISPLAY.get(cat, {})
        color = getattr(c, info.get("color", "RESET"), c.RESET)
        score = email["_composite_score"]
        sender = extract_sender_name(email.get("from", ""))[:20]
        subject = email.get("subject", "")[:40]
        vip_badge = " [VIP]" if email.get("_is_vip") else ""
        unread = f" {c.RED}●{c.RESET}" if email.get("is_unread") else ""

        score_bar = "█" * int(score * 10) + "░" * (10 - int(score * 10))
        print(f"  {info.get('emoji', '❓')} {score_bar} {score:.2f}  "
              f"{color}{subject}{c.RESET}{vip_badge}{unread}")
        print(f"     {c.DIM}From: {sender}  •  "
              f"{email.get('date', datetime.now()).strftime('%I:%M %p') if hasattr(email.get('date'), 'strftime') else ''}"
              f"{c.RESET}")

        analysis = email.get("_analysis", {})
        if analysis.get("action_items"):
            for item in analysis["action_items"][:2]:
                print(f"     {c.YELLOW}→ {item[:80]}{c.RESET}")
        print()


def _save_triage_report(emails: list, hours: int, output_dir: str):
    """Save markdown triage report."""
    os.makedirs(output_dir, exist_ok=True)
    filepath = os.path.join(output_dir, f"triage-{datetime.now().strftime('%Y-%m-%d')}.md")

    lines = [
        f"# Smart Triage — Last {hours} Hours",
        f"> Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"> Emails: {len(emails)}",
        "",
        "## Priority Queue",
        "",
        "| Score | Category | From | Subject | VIP | State |",
        "|-------|----------|------|---------|-----|-------|",
    ]

    for e in emails:
        cat = e["_triage_category"]
        info = CATEGORY_DISPLAY.get(cat, {})
        sender = extract_sender_name(e.get("from", "")).replace("|", "\\|")[:25]
        subject = e.get("subject", "").replace("|", "\\|")[:45]
        vip = "VIP" if e.get("_is_vip") else ""
        state = e.get("_thread_state", "")
        lines.append(f"| {e['_composite_score']:.2f} | {info.get('emoji', '')} {cat} | {sender} | {subject} | {vip} | {state} |")

    lines.append("")

    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"  Report saved: {filepath}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Smart Email Triage — AI-powered semantic triage with composite scoring",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--hours", type=int, default=24,
                        help="Hours to look back (default: 24)")
    parser.add_argument("--use-ai", action="store_true", default=True,
                        help="Use AI analysis (default: True)")
    parser.add_argument("--no-ai", action="store_true",
                        help="Disable AI analysis, use heuristics only")
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--nfs-path", type=str, default=None)
    parser.add_argument("--output-dir", type=str, default=".tmp/smart-triage")
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    if args.no_ai:
        args.use_ai = False

    # Resolve paths
    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    # API key
    api_key = args.api_key or load_env_key("GEMINI_API_KEY")
    if args.use_ai and not api_key:
        print(f"{c.YELLOW}Warning: No API key found, falling back to heuristic mode{c.RESET}")
        args.use_ai = False

    print(f"\n{c.BOLD}Smart Email Triage{c.RESET}")
    print(f"{c.DIM}{'─' * 45}{c.RESET}")

    # Auth
    scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    service = authenticate(creds_path, token_path, scopes)
    print(f"  {c.GREEN}Authenticated{c.RESET}")

    # Run pipeline
    run_smart_triage(
        service, args.hours, api_key, args.model,
        args.nfs_path, args.use_ai, args.output_dir, c
    )

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
