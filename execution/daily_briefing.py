#!/usr/bin/env python3
"""
Daily Intelligence Briefing
----------------------------
Comprehensive morning and evening briefings pulling from all intelligence sources.

Morning (8 AM):
  1. Priority inbox — top emails needing attention (smart_triage)
  2. Threads needing your reply (thread_analyzer)
  3. Overdue follow-ups (followup_tracker)
  4. Today's deadlines (proactive_assistant)
  5. Today's meetings + context (meeting_intel)
  6. VIP activity overnight (proactive_assistant)

Evening (5 PM):
  1. Day in review — emails handled, drafts sent, threads resolved
  2. Newsletter/learning digest (proactive_assistant)
  3. Stale threads going cold (proactive_assistant)
  4. Tomorrow's calendar preview (meeting_intel)
  5. Weekly stats snapshot (email_analytics)
  6. System health — draft approval rate, learning progress
"""

import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText

from execution.gmail_utils import (
    authenticate, Color, NO_COLOR, load_env_key, get_default_paths,
    get_user_email, load_json,
)
from execution.data_stores import (
    load_thread_states, load_contacts, load_deadlines,
    load_followups, load_analytics, load_draft_events,
    load_sender_scores,
)

try:
    import google.generativeai as genai
except ImportError:
    genai = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
]


# ---------------------------------------------------------------------------
# Section Builders
# ---------------------------------------------------------------------------

def _build_priority_inbox_section(nfs_path: str) -> str:
    """Section 1: Priority inbox from activity logs."""
    log_file = os.path.join(nfs_path, "activity_log.jsonl") if nfs_path else ""
    if not os.path.exists(log_file):
        return ""

    logs = []
    try:
        with open(log_file, "r") as f:
            for line in f.readlines()[-50:]:
                try:
                    entry = json.loads(line.strip())
                    logs.append(entry)
                except (json.JSONDecodeError, ValueError):
                    pass
    except OSError:
        return ""

    if not logs:
        return ""

    # Filter to last 12 hours
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    recent = [l for l in logs if l.get("timestamp", "") >= cutoff]

    if not recent:
        return ""

    lines = ["## Priority Actions\n"]
    draft_logs = [l for l in recent if "Draft" in l.get("action_type", "")]
    label_logs = [l for l in recent if "Label" in l.get("action_type", "")]
    alert_logs = [l for l in recent if "Alert" in l.get("action_type", "")]
    other_logs = [l for l in recent if l not in draft_logs + label_logs + alert_logs]

    if alert_logs:
        lines.append("### Alerts")
        for log in alert_logs[:5]:
            lines.append(f"- **{log.get('action_type')}**: {log.get('details', '')}")
            if log.get("notes"):
                lines.append(f"  {log['notes'][:100]}")
        lines.append("")

    if draft_logs:
        lines.append(f"### Drafts Created: {len(draft_logs)}")
        for log in draft_logs[:5]:
            lines.append(f"- {log.get('details', '')}")
        lines.append("")

    if label_logs:
        lines.append(f"### Labels Applied: {len(label_logs)}")
        for log in label_logs[:3]:
            lines.append(f"- {log.get('details', '')}")
        lines.append("")

    return "\n".join(lines)


def _build_threads_section(nfs_path: str) -> str:
    """Section 2: Threads needing your reply."""
    thread_data = load_thread_states(nfs_path)
    threads = thread_data.get("threads", {})

    ball_in_court = []
    overdue = []

    for tid, state in threads.items():
        s = state.get("state", "")
        if s == "BALL_IN_YOUR_COURT":
            ball_in_court.append(state)
        elif s == "OVERDUE":
            overdue.append(state)

    if not ball_in_court and not overdue:
        return ""

    lines = ["## Threads Needing Your Reply\n"]

    if overdue:
        lines.append(f"### Overdue ({len(overdue)})")
        for t in sorted(overdue, key=lambda x: -x.get("days_since_last_activity", 0))[:5]:
            days = t.get("days_since_last_activity", 0)
            lines.append(f"- **{t.get('subject', '?')[:50]}** — "
                         f"{t.get('last_sender_name', '?')} ({days}d ago)")
        lines.append("")

    if ball_in_court:
        lines.append(f"### Awaiting Your Response ({len(ball_in_court)})")
        for t in ball_in_court[:8]:
            lines.append(f"- {t.get('subject', '?')[:50]} — "
                         f"{t.get('last_sender_name', '?')}")
            if t.get("ai_summary"):
                lines.append(f"  *{t['ai_summary'][:80]}*")
        lines.append("")

    return "\n".join(lines)


def _build_followups_section(nfs_path: str) -> str:
    """Section 3: Overdue follow-ups."""
    followups_data = load_followups(nfs_path)
    followups = followups_data.get("followups", [])

    active = [f for f in followups
              if f.get("status") in ("waiting", "nudged")
              and f.get("days_waiting", 0) > 0]

    if not active:
        return ""

    active.sort(key=lambda f: -f.get("days_waiting", 0))

    lines = [f"## Follow-ups Awaiting Reply ({len(active)})\n"]
    for f in active[:8]:
        emoji = "🔴" if f.get("days_waiting", 0) >= 5 else "🟡"
        nudge = f" (nudged {f['nudge_count']}x)" if f.get("nudge_count", 0) > 0 else ""
        lines.append(f"- {emoji} **{f.get('recipient_name', f.get('recipient', '?'))[:25]}** — "
                     f"{f.get('subject', '?')[:35]} — {f.get('days_waiting', 0)}d{nudge}")
    lines.append("")

    return "\n".join(lines)


def _build_deadlines_section(nfs_path: str) -> str:
    """Section 4: Today's deadlines."""
    deadlines_data = load_deadlines(nfs_path)
    deadlines = deadlines_data.get("deadlines", [])

    now = datetime.now(timezone.utc)
    today_end = now.replace(hour=23, minute=59, second=59)

    upcoming = []
    for dl in deadlines:
        if dl.get("status") in ("passed", "dismissed"):
            continue
        dl_date = dl.get("deadline_date", "none")
        if dl_date == "none":
            continue
        try:
            dt = datetime.fromisoformat(dl_date.replace("Z", "+00:00"))
            if dt <= today_end:
                hours_left = max(0, (dt - now).total_seconds() / 3600)
                upcoming.append({**dl, "_hours_left": hours_left})
        except (ValueError, TypeError):
            pass

    if not upcoming:
        return ""

    upcoming.sort(key=lambda d: d["_hours_left"])

    lines = [f"## Today's Deadlines ({len(upcoming)})\n"]
    for dl in upcoming:
        hours = dl["_hours_left"]
        emoji = "🔴" if hours < 2 else ("🟡" if hours < 8 else "🟢")
        time_str = f"{int(hours)}h left" if hours >= 1 else "OVERDUE"
        lines.append(f"- {emoji} **{dl.get('subject', '?')[:40]}** — "
                     f"{dl.get('deadline_text', '?')} ({time_str})")
    lines.append("")

    return "\n".join(lines)


def _build_vip_section(nfs_path: str) -> str:
    """Section 6: VIP activity."""
    log_file = os.path.join(nfs_path, "activity_log.jsonl") if nfs_path else ""
    if not os.path.exists(log_file):
        return ""

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    vip_logs = []

    try:
        with open(log_file, "r") as f:
            for line in f.readlines()[-100:]:
                try:
                    entry = json.loads(line.strip())
                    if "VIP" in entry.get("action_type", "") and entry.get("timestamp", "") >= cutoff:
                        vip_logs.append(entry)
                except (json.JSONDecodeError, ValueError):
                    pass
    except OSError:
        return ""

    if not vip_logs:
        return ""

    lines = ["## VIP Activity\n"]
    for log in vip_logs[:5]:
        lines.append(f"- ⭐ {log.get('details', '')}")
        if log.get("notes"):
            lines.append(f"  {log['notes'][:100]}")
    lines.append("")

    return "\n".join(lines)


def _build_day_review_section(nfs_path: str) -> str:
    """Evening: Day in review stats."""
    log_file = os.path.join(nfs_path, "activity_log.jsonl") if nfs_path else ""
    if not os.path.exists(log_file):
        return ""

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_logs = []

    try:
        with open(log_file, "r") as f:
            for line in f.readlines()[-200:]:
                try:
                    entry = json.loads(line.strip())
                    if entry.get("timestamp", "").startswith(today):
                        today_logs.append(entry)
                except (json.JSONDecodeError, ValueError):
                    pass
    except OSError:
        return ""

    if not today_logs:
        return ""

    # Count by action type
    counts = {}
    for log in today_logs:
        at = log.get("action_type", "Other")
        counts[at] = counts.get(at, 0) + 1

    lines = ["## Day in Review\n"]
    lines.append(f"Total actions today: **{len(today_logs)}**\n")
    for action_type, count in sorted(counts.items(), key=lambda x: -x[1]):
        lines.append(f"- {action_type}: {count}")
    lines.append("")

    return "\n".join(lines)


def _build_stale_threads_section(nfs_path: str) -> str:
    """Evening: Stale threads going cold."""
    thread_data = load_thread_states(nfs_path)
    threads = thread_data.get("threads", {})

    stale = []
    for tid, state in threads.items():
        if state.get("state") == "RESOLVED":
            continue
        days = state.get("days_since_last_activity", 0)
        if days >= 7:
            stale.append(state)

    if not stale:
        return ""

    stale.sort(key=lambda t: -t.get("days_since_last_activity", 0))

    lines = [f"## Conversations Going Cold ({len(stale)})\n"]
    for t in stale[:5]:
        lines.append(f"- {t.get('subject', '?')[:45]} — "
                     f"{t.get('days_since_last_activity', 0)}d inactive")
    lines.append("")

    return "\n".join(lines)


def _build_stats_section(nfs_path: str) -> str:
    """Evening: Weekly stats snapshot."""
    analytics = load_analytics(nfs_path)
    snapshots = analytics.get("snapshots", [])

    if not snapshots:
        return ""

    # Last 7 days
    recent = snapshots[-7:]

    total_received = sum(s.get("received_count", 0) for s in recent)
    total_sent = sum(s.get("sent_count", 0) for s in recent)
    avg_inbox = sum(s.get("inbox_count", 0) for s in recent) / max(len(recent), 1)

    lines = ["## Weekly Stats\n"]
    lines.append(f"- Emails received (7d): **{total_received}**")
    lines.append(f"- Emails sent (7d): **{total_sent}**")
    lines.append(f"- Avg inbox size: **{avg_inbox:.0f}**")

    # Draft stats
    draft_events = load_draft_events(nfs_path, last_n=100)
    if draft_events:
        sent = sum(1 for e in draft_events if e.get("action") in ("sent", "sent_as_is"))
        edited = sum(1 for e in draft_events if e.get("action") == "edited")
        deleted = sum(1 for e in draft_events if e.get("action") == "deleted")
        total = sent + edited + deleted
        if total > 0:
            lines.append(f"- Draft approval rate: **{(sent + edited) / total * 100:.0f}%** "
                         f"({sent} sent, {edited} edited, {deleted} deleted)")

    lines.append("")
    return "\n".join(lines)


def _build_system_health_section(nfs_path: str) -> str:
    """Evening: System health."""
    scores_data = load_sender_scores(nfs_path)
    scores = scores_data.get("scores", {})

    contacts_data = load_contacts(nfs_path)
    contacts = contacts_data.get("contacts", {})

    vip_count = sum(1 for c in contacts.values() if c.get("is_vip"))

    lines = ["## System Health\n"]
    lines.append(f"- Contacts tracked: **{len(contacts)}** ({vip_count} VIPs)")
    lines.append(f"- Sender scores tracked: **{len(scores)}**")
    lines.append(f"- Data updated: {scores_data.get('updated_at', 'never')[:10]}")
    lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Briefing Generation
# ---------------------------------------------------------------------------

def generate_briefing(nfs_path: str, api_key: str, model_name: str,
                      briefing_type: str = "morning") -> str:
    """Generate a comprehensive intelligence briefing.

    Args:
        nfs_path: Path to NFS data store
        api_key: Gemini API key
        model_name: Gemini model name
        briefing_type: "morning" or "evening"

    Returns:
        Formatted briefing text
    """
    sections = []

    if briefing_type == "morning":
        sections.append(_build_priority_inbox_section(nfs_path))
        sections.append(_build_threads_section(nfs_path))
        sections.append(_build_followups_section(nfs_path))
        sections.append(_build_deadlines_section(nfs_path))
        sections.append(_build_vip_section(nfs_path))
    else:  # evening
        sections.append(_build_day_review_section(nfs_path))
        sections.append(_build_stale_threads_section(nfs_path))
        sections.append(_build_stats_section(nfs_path))
        sections.append(_build_system_health_section(nfs_path))

    # Filter empty sections
    sections = [s for s in sections if s.strip()]

    if not sections:
        return f"No {'morning' if briefing_type == 'morning' else 'evening'} briefing data available."

    raw_content = "\n".join(sections)

    # Use Gemini to polish into a cohesive briefing
    if api_key and genai:
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel(model_name)

        time_of_day = "morning" if briefing_type == "morning" else "evening"
        prompt = f"""You are an Executive Assistant creating a {time_of_day} briefing for Brian Acquisto.

Organize and polish this raw data into a professional, concise briefing email.

RAW DATA:
{raw_content}

INSTRUCTIONS:
1. Start with a friendly {time_of_day} greeting
2. Keep the section structure but make it scannable
3. Highlight the most critical items first
4. Use bullet points and bold for emphasis
5. Keep it concise — this should take 2 minutes to read
6. End with "End of {'Morning' if briefing_type == 'morning' else 'Evening'} Briefing"
7. Use professional Markdown formatting"""

        try:
            response = model.generate_content(prompt)
            return response.text.strip()
        except Exception as e:
            print(f"[Briefing AI Error] {e}")
            # Fall back to raw sections
            pass

    # Raw fallback
    header = (f"# {'Morning' if briefing_type == 'morning' else 'Evening'} Intelligence Briefing\n"
              f"> {datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n")
    return header + raw_content + "\n\nEnd of Briefing."


# ---------------------------------------------------------------------------
# Send Email
# ---------------------------------------------------------------------------

def send_briefing(service, body: str, briefing_type: str = "morning"):
    """Draft the briefing in Gmail with retry logic."""
    from googleapiclient.errors import HttpError

    user_email = get_user_email(service)

    emoji = "☀️" if briefing_type == "morning" else "🌙"
    label = "Morning" if briefing_type == "morning" else "Evening"

    message = MIMEText(body)
    message["to"] = user_email
    message["subject"] = f"{emoji} {label} Briefing — {datetime.now().strftime('%Y-%m-%d')}"

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    retries = 3
    for attempt in range(retries):
        try:
            service.users().drafts().create(
                userId="me",
                body={"message": {"raw": raw}}
            ).execute()
            print(f"  {label} briefing draft created.")
            return True
        except HttpError as error:
            if error.resp.status in [403, 429]:
                wait_time = (2 ** attempt) + 1
                if attempt < retries - 1:
                    print(f"  Rate limit hit. Retrying in {wait_time}s...")
                    time.sleep(wait_time)
                    continue
            print(f"  Failed to create draft: {error}")
            return False
        except Exception as e:
            print(f"  Unexpected error: {e}")
            return False
    return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description="Daily Intelligence Briefing — comprehensive morning/evening email briefings",
    )
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--nfs-path", default="/data")
    parser.add_argument("--credentials", default=None)
    parser.add_argument("--type", choices=["morning", "evening"], default="morning",
                        help="Briefing type (default: morning)")
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--preview", action="store_true",
                        help="Print briefing to console without creating draft")
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args()

    c = NO_COLOR if args.no_color else Color

    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    print(f"\n{c.BOLD}Daily Intelligence Briefing{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    # Generate briefing
    briefing = generate_briefing(args.nfs_path, api_key, args.model, args.type)

    if args.preview:
        print(f"\n{briefing}")
    else:
        # Authenticate and send
        creds_path, token_path = get_default_paths()
        if args.credentials:
            creds_path = args.credentials

        service = authenticate(creds_path, token_path, SCOPES)
        send_briefing(service, briefing, args.type)

    print(f"\n{c.BOLD}Done!{c.RESET}\n")
