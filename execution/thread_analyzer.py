#!/usr/bin/env python3
"""
Thread Analyzer
---------------
Analyzes email threads as conversations (not individual messages) and tracks
their state through a deterministic state machine.

Thread State Machine:
    NEW -> BALL_IN_YOUR_COURT -> RESPONDED -> WAITING_FOR_THEM -> RESOLVED
                                                    |
                                               OVERDUE (>N days)

Usage:
    python execution/thread_analyzer.py --analyze [--hours 72]
    python execution/thread_analyzer.py --report [--active-only]
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

from execution.gmail_utils import (
    authenticate,
    parse_email_address,
    extract_sender_name,
    extract_body,
    Color,
    NO_COLOR,
    load_env_key,
    get_default_paths,
    get_user_email,
)
from execution.data_stores import (
    load_thread_states,
    save_thread_states,
    upsert_thread_state,
)

try:
    import google.generativeai as genai
except ImportError:
    genai = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

OVERDUE_DAYS = 3
RESOLVED_DAYS = 14
MAX_THREADS_PER_RUN = 200
THREAD_FETCH_DELAY = 0.1  # seconds between thread.get() calls
SUMMARY_BATCH_SIZE = 5
BODY_PREVIEW_CHARS = 500
DEFAULT_HOURS = 72
DEFAULT_MODEL = "gemini-2.0-flash"

# Display order for thread states
STATE_DISPLAY_ORDER = [
    "BALL_IN_YOUR_COURT",
    "OVERDUE",
    "WAITING_FOR_THEM",
    "NEW",
    "RESPONDED",
    "RESOLVED",
]


# ---------------------------------------------------------------------------
# Thread Timeline Builder
# ---------------------------------------------------------------------------

def build_thread_timeline(thread_data: dict, user_email: str) -> list:
    """Parse a thread.get() response into a chronological message timeline.

    Args:
        thread_data: Full thread response from Gmail API (format='full').
        user_email: The authenticated user's email address.

    Returns:
        List of message dicts sorted by date ascending:
        [
            {
                "message_id": str,
                "sender": str,
                "sender_email": str,
                "is_me": bool,
                "date": datetime,
                "subject": str,
                "snippet": str,
                "body": str (first 500 chars)
            }, ...
        ]
    """
    messages = thread_data.get("messages", [])
    timeline = []
    user_email_lower = user_email.lower()

    for msg in messages:
        headers = {}
        for h in msg.get("payload", {}).get("headers", []):
            headers[h["name"].lower()] = h["value"]

        # Parse sender
        from_header = headers.get("from", "unknown")
        sender_name, sender_email = parse_email_address(from_header)
        if not sender_name:
            sender_name = extract_sender_name(from_header)

        # Parse date
        date_str = headers.get("date", "")
        try:
            date = parsedate_to_datetime(date_str)
            # Ensure timezone-aware
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
        except Exception:
            date = datetime.now(timezone.utc)

        # Determine if this message is from the user
        is_me = sender_email == user_email_lower

        # Extract body (truncated)
        body = extract_body(msg.get("payload", {}))
        body_preview = body[:BODY_PREVIEW_CHARS] if body else ""

        # Subject
        subject = headers.get("subject", "(no subject)")

        # Snippet
        import html
        snippet = html.unescape(msg.get("snippet", ""))

        timeline.append({
            "message_id": msg.get("id", ""),
            "sender": sender_name or sender_email,
            "sender_email": sender_email,
            "is_me": is_me,
            "date": date,
            "subject": subject,
            "snippet": snippet,
            "body": body_preview,
        })

    # Sort chronologically (oldest first)
    timeline.sort(key=lambda m: m["date"])
    return timeline


# ---------------------------------------------------------------------------
# Thread State Classifier
# ---------------------------------------------------------------------------

def classify_thread_state(timeline: list, user_email: str) -> dict:
    """Deterministic state classification for a thread.

    Args:
        timeline: Chronological list of messages from build_thread_timeline().
        user_email: The authenticated user's email address.

    Returns:
        {
            "state": str,
            "days_since_last_activity": int,
            "message_count": int,
            "participants": list[str],
            "last_sender": str,
            "last_sender_name": str,
            "last_message_date": str (ISO),
            "subject": str,
        }
    """
    if not timeline:
        return {
            "state": "NEW",
            "days_since_last_activity": 0,
            "message_count": 0,
            "participants": [],
            "last_sender": "",
            "last_sender_name": "",
            "last_message_date": None,
            "subject": "",
        }

    now = datetime.now(timezone.utc)
    last_msg = timeline[-1]
    last_date = last_msg["date"]

    # Ensure last_date is timezone-aware for comparison
    if last_date.tzinfo is None:
        last_date = last_date.replace(tzinfo=timezone.utc)

    days_since = (now - last_date).days

    # Collect all participants
    participants = list({m["sender_email"] for m in timeline})

    # Build base result
    result = {
        "days_since_last_activity": days_since,
        "message_count": len(timeline),
        "participants": participants,
        "last_sender": last_msg["sender_email"],
        "last_sender_name": last_msg["sender"],
        "last_message_date": last_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subject": timeline[0]["subject"],  # use first message subject
    }

    # State classification
    if days_since >= RESOLVED_DAYS:
        result["state"] = "RESOLVED"
    elif last_msg["is_me"]:
        # I sent the last message
        if days_since >= OVERDUE_DAYS:
            result["state"] = "OVERDUE"
        else:
            result["state"] = "WAITING_FOR_THEM"
    else:
        # Someone else sent the last message
        result["state"] = "BALL_IN_YOUR_COURT"

    return result


# ---------------------------------------------------------------------------
# AI Thread Summaries
# ---------------------------------------------------------------------------

def generate_thread_summaries(
    threads_with_timelines: list,
    api_key: str,
    model_name: str,
) -> dict:
    """Generate AI summaries for active threads using Gemini.

    Args:
        threads_with_timelines: List of (thread_id, timeline, state_info) tuples.
        api_key: Gemini API key.
        model_name: Gemini model name.

    Returns:
        Dict mapping thread_id -> summary string.
    """
    if not genai:
        print("  [WARN] google-generativeai not installed, skipping summaries")
        return {}

    if not api_key:
        print("  [WARN] No Gemini API key, skipping summaries")
        return {}

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    summaries = {}

    # Filter to active threads only (not RESOLVED)
    active = [
        (tid, tl, si)
        for tid, tl, si in threads_with_timelines
        if si.get("state") != "RESOLVED"
    ]

    if not active:
        return summaries

    # Process in batches
    for batch_start in range(0, len(active), SUMMARY_BATCH_SIZE):
        batch = active[batch_start : batch_start + SUMMARY_BATCH_SIZE]

        # Build prompt with all threads in this batch
        prompt_parts = [
            "Summarize each email thread below in 1-2 sentences. "
            "Focus on the current state of the conversation and what action "
            "is needed next. Return one summary per thread, prefixed with "
            "the thread number.\n\n"
        ]

        for i, (thread_id, timeline, state_info) in enumerate(batch, 1):
            prompt_parts.append(f"--- Thread {i} (State: {state_info['state']}) ---")
            prompt_parts.append(f"Subject: {state_info.get('subject', '(no subject)')}")
            for msg in timeline[-6:]:  # Last 6 messages for context
                sender_label = "Me" if msg["is_me"] else msg["sender"]
                date_str = msg["date"].strftime("%Y-%m-%d")
                body_snippet = msg["body"][:300] if msg["body"] else msg["snippet"]
                prompt_parts.append(f"\n[{sender_label} - {date_str}]")
                prompt_parts.append(body_snippet)
            prompt_parts.append("")

        prompt = "\n".join(prompt_parts)

        try:
            response = model.generate_content(prompt)
            response_text = response.text.strip()

            # Parse response - look for "Thread N:" or "N." or "N:" patterns
            lines = response_text.split("\n")
            current_idx = 0
            current_summary_lines = []

            for line in lines:
                line_stripped = line.strip()
                if not line_stripped:
                    continue

                # Check if this line starts a new thread summary
                match = re.match(
                    r"(?:Thread\s+)?(\d+)[.:)\-]\s*(.*)", line_stripped, re.IGNORECASE
                )
                if match:
                    # Save previous summary if any
                    if current_summary_lines and 0 <= current_idx - 1 < len(batch):
                        tid = batch[current_idx - 1][0]
                        summaries[tid] = " ".join(current_summary_lines).strip()

                    current_idx = int(match.group(1))
                    remainder = match.group(2).strip()
                    current_summary_lines = [remainder] if remainder else []
                else:
                    current_summary_lines.append(line_stripped)

            # Save last summary
            if current_summary_lines and 0 <= current_idx - 1 < len(batch):
                tid = batch[current_idx - 1][0]
                summaries[tid] = " ".join(current_summary_lines).strip()

            # If parsing failed, try assigning the whole response to a single thread
            if not summaries and len(batch) == 1:
                summaries[batch[0][0]] = response_text[:300]

        except Exception as e:
            print(f"  [WARN] Gemini summary batch failed: {e}")

        # Rate limit between batches
        if batch_start + SUMMARY_BATCH_SIZE < len(active):
            time.sleep(1.0)

    return summaries


# ---------------------------------------------------------------------------
# Thread Fetching Utilities
# ---------------------------------------------------------------------------

def fetch_thread_messages(service, thread_id: str, max_chars: int = 8000) -> str:
    """Public utility for other scripts to get thread context.

    Returns the full chronological text of a thread, capped at max_chars.
    Format: "From: NAME (DATE)\\nSUBJECT\\nBODY\\n---\\n" for each message.

    Args:
        service: Gmail API service object.
        thread_id: Gmail thread ID.
        max_chars: Maximum total characters to return.

    Returns:
        Formatted thread text string.
    """
    try:
        thread_data = service.users().threads().get(
            userId="me", id=thread_id, format="full"
        ).execute()
    except Exception as e:
        return f"[Error fetching thread {thread_id}: {e}]"

    user_email = get_user_email(service)
    timeline = build_thread_timeline(thread_data, user_email)

    parts = []
    total_chars = 0

    for msg in timeline:
        date_str = msg["date"].strftime("%Y-%m-%d %H:%M")
        sender = "Me" if msg["is_me"] else msg["sender"]
        body = msg["body"] or msg["snippet"]

        entry = f"From: {sender} ({date_str})\n{msg['subject']}\n{body}\n---\n"

        if total_chars + len(entry) > max_chars:
            # Include truncation notice and fit what we can
            remaining = max_chars - total_chars - 30
            if remaining > 0:
                parts.append(entry[:remaining] + "\n[truncated]")
            break

        parts.append(entry)
        total_chars += len(entry)

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Main Analysis Function
# ---------------------------------------------------------------------------

def analyze_threads(
    service,
    hours: int,
    api_key: str,
    model_name: str,
    nfs_path: str,
    c,
    dry_run: bool = False,
) -> dict:
    """Main thread analysis function.

    Fetches threads from inbox, builds timelines, classifies states,
    generates AI summaries, and saves to thread_state.json.

    Args:
        service: Gmail API service object.
        hours: Look-back window in hours.
        api_key: Gemini API key for summaries.
        model_name: Gemini model name.
        nfs_path: NFS path for data storage (or None for local).
        c: Color object for console output.
        dry_run: If True, don't save state.

    Returns:
        Dict of thread states keyed by thread_id.
    """
    print(f"\n{c.BOLD}Thread Analysis{c.RESET}")
    print(f"  Looking back {hours} hours...\n")

    # Get user email for is_me detection
    user_email = get_user_email(service)
    print(f"  User email: {c.CYAN}{user_email}{c.RESET}")

    # Step 1: Fetch thread IDs from inbox
    print(f"  Fetching threads from inbox...")
    all_thread_ids = []
    page_token = None
    page = 0

    while True:
        page += 1
        sys.stdout.write(f"\r  Listing page {page}...")
        sys.stdout.flush()

        kwargs = {
            "userId": "me",
            "q": f"newer_than:{hours}h",
            "maxResults": 500,
        }
        if page_token:
            kwargs["pageToken"] = page_token

        results = service.users().threads().list(**kwargs).execute()
        threads = results.get("threads", [])
        all_thread_ids.extend(t["id"] for t in threads)

        if len(all_thread_ids) >= MAX_THREADS_PER_RUN:
            all_thread_ids = all_thread_ids[:MAX_THREADS_PER_RUN]
            break

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"\r  Found {len(all_thread_ids)} thread(s) across {page} page(s)")

    if not all_thread_ids:
        print(f"  {c.DIM}No threads found.{c.RESET}")
        return {}

    # Step 2: Fetch full thread data and build timelines
    print(f"  Fetching thread details...")
    threads_with_timelines = []
    thread_states = {}

    for i, thread_id in enumerate(all_thread_ids):
        sys.stdout.write(
            f"\r  Processing thread {i + 1}/{len(all_thread_ids)}..."
        )
        sys.stdout.flush()

        try:
            thread_data = service.users().threads().get(
                userId="me", id=thread_id, format="full"
            ).execute()
        except Exception as e:
            print(f"\n  [WARN] Failed to fetch thread {thread_id}: {e}")
            continue

        # Build timeline
        timeline = build_thread_timeline(thread_data, user_email)

        # Classify state
        state_info = classify_thread_state(timeline, user_email)
        state_info["thread_id"] = thread_id

        threads_with_timelines.append((thread_id, timeline, state_info))
        thread_states[thread_id] = state_info

        # Rate limit
        time.sleep(THREAD_FETCH_DELAY)

    print(f"\r  Processed {len(threads_with_timelines)} thread(s)              ")

    # Step 3: Generate AI summaries for active threads
    if api_key:
        print(f"  Generating AI summaries...")
        summaries = generate_thread_summaries(
            threads_with_timelines, api_key, model_name
        )
        for thread_id, summary in summaries.items():
            if thread_id in thread_states:
                thread_states[thread_id]["ai_summary"] = summary
        print(f"  Generated {len(summaries)} summary(ies)")
    else:
        print(f"  {c.DIM}Skipping AI summaries (no API key){c.RESET}")

    # Step 4: Save to thread_state.json
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not dry_run:
        existing = load_thread_states(nfs_path)
        for thread_id, state_info in thread_states.items():
            entry = {
                "thread_id": thread_id,
                "state": state_info["state"],
                "subject": state_info["subject"],
                "participants": state_info["participants"],
                "message_count": state_info["message_count"],
                "last_sender": state_info["last_sender"],
                "last_sender_name": state_info["last_sender_name"],
                "last_message_date": state_info["last_message_date"],
                "days_since_last_activity": state_info["days_since_last_activity"],
                "ai_summary": state_info.get("ai_summary", ""),
                "updated_at": now_iso,
            }
            existing["threads"][thread_id] = entry

        save_thread_states(existing, nfs_path)
        print(f"  {c.GREEN}Saved {len(thread_states)} thread states{c.RESET}")
    else:
        print(f"  {c.YELLOW}[DRY RUN] Would save {len(thread_states)} thread states{c.RESET}")

    return thread_states


# ---------------------------------------------------------------------------
# Console Report
# ---------------------------------------------------------------------------

def print_thread_report(nfs_path: str, active_only: bool, c):
    """Print a formatted thread state report from saved data.

    Args:
        nfs_path: NFS path for data storage (or None for local).
        active_only: If True, only show non-RESOLVED threads.
        c: Color object for console output.
    """
    data = load_thread_states(nfs_path)
    threads = data.get("threads", {})

    if not threads:
        print(f"\n  {c.DIM}No thread data found. Run --analyze first.{c.RESET}")
        return

    # Group threads by state
    by_state = {}
    for thread_id, entry in threads.items():
        state = entry.get("state", "NEW")
        if active_only and state == "RESOLVED":
            continue
        by_state.setdefault(state, []).append(entry)

    # State colors
    state_colors = {
        "BALL_IN_YOUR_COURT": c.RED,
        "OVERDUE": c.YELLOW,
        "WAITING_FOR_THEM": c.BLUE,
        "NEW": c.CYAN,
        "RESPONDED": c.GREEN,
        "RESOLVED": c.DIM,
    }

    # State labels (human-readable)
    state_labels = {
        "BALL_IN_YOUR_COURT": "Ball In Your Court",
        "OVERDUE": "Overdue (Waiting >3 days)",
        "WAITING_FOR_THEM": "Waiting For Them",
        "NEW": "New",
        "RESPONDED": "Responded",
        "RESOLVED": "Resolved (Inactive >14 days)",
    }

    total_active = sum(
        len(entries)
        for state, entries in by_state.items()
        if state != "RESOLVED"
    )
    total_all = sum(len(entries) for entries in by_state.values())

    print(f"\n{c.BOLD}{'=' * 60}{c.RESET}")
    print(f"{c.BOLD}  Thread State Report{c.RESET}")
    print(f"  {c.DIM}{total_active} active / {total_all} total threads{c.RESET}")
    if data.get("updated_at"):
        print(f"  {c.DIM}Last updated: {data['updated_at']}{c.RESET}")
    print(f"{c.BOLD}{'=' * 60}{c.RESET}")

    for state in STATE_DISPLAY_ORDER:
        entries = by_state.get(state, [])
        if not entries:
            continue

        color = state_colors.get(state, c.RESET)
        label = state_labels.get(state, state)

        print(f"\n{color}{c.BOLD}  {label} ({len(entries)}){c.RESET}")
        print(f"  {c.DIM}{'-' * 50}{c.RESET}")

        # Sort by days_since_last_activity (most urgent first for actionable states)
        if state in ("BALL_IN_YOUR_COURT", "OVERDUE"):
            entries.sort(key=lambda e: e.get("days_since_last_activity", 0), reverse=True)
        else:
            entries.sort(key=lambda e: e.get("days_since_last_activity", 0))

        for entry in entries:
            subject = entry.get("subject", "(no subject)")
            if len(subject) > 50:
                subject = subject[:47] + "..."

            last_sender = entry.get("last_sender_name", entry.get("last_sender", ""))
            days = entry.get("days_since_last_activity", 0)
            msg_count = entry.get("message_count", 0)

            # Time indicator
            if days == 0:
                time_str = "today"
            elif days == 1:
                time_str = "1 day ago"
            else:
                time_str = f"{days} days ago"

            print(f"  {color}{subject}{c.RESET}")
            print(
                f"    {c.DIM}Last: {last_sender}  |  "
                f"{msg_count} msg(s)  |  {time_str}{c.RESET}"
            )

            # Show AI summary if available
            summary = entry.get("ai_summary", "")
            if summary:
                # Wrap summary to fit console width
                if len(summary) > 80:
                    summary = summary[:77] + "..."
                print(f"    {c.DIM}{summary}{c.RESET}")

            print()

    print(f"{c.BOLD}{'=' * 60}{c.RESET}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Thread Analyzer - Analyze email threads as conversations"
    )

    # Actions
    parser.add_argument(
        "--analyze",
        action="store_true",
        help="Run thread analysis",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Print thread state report",
    )

    # Options
    parser.add_argument(
        "--hours",
        type=int,
        default=DEFAULT_HOURS,
        help=f"Look back N hours (default: {DEFAULT_HOURS})",
    )
    parser.add_argument(
        "--active-only",
        action="store_true",
        help="Only show active (non-RESOLVED) threads",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze without saving state",
    )

    # Paths and credentials
    parser.add_argument(
        "--credentials",
        type=str,
        default=None,
        help="Path to credentials.json",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="Gemini API key",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"Gemini model name (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--nfs-path",
        type=str,
        default=None,
        help="NFS path for data storage",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored output",
    )

    args = parser.parse_args()

    # Set up colors
    c = NO_COLOR if args.no_color else Color

    # Handle no action specified
    if not args.analyze and not args.report:
        parser.print_help()
        sys.exit(1)

    # Report mode doesn't need Gmail auth
    if args.report and not args.analyze:
        print_thread_report(args.nfs_path, args.active_only, c)
        return

    # Authenticate for analysis
    creds_path = args.credentials
    if not creds_path:
        creds_path, token_path = get_default_paths()
    else:
        token_path = os.path.join(os.path.dirname(creds_path), "token.json")

    print(f"{c.BOLD}Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)

    # Resolve API key
    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    # Run analysis
    if args.analyze:
        analyze_threads(
            service=service,
            hours=args.hours,
            api_key=api_key,
            model_name=args.model,
            nfs_path=args.nfs_path,
            c=c,
            dry_run=args.dry_run,
        )

        # Also print report after analysis if requested
        if args.report:
            print_thread_report(args.nfs_path, args.active_only, c)
        else:
            # Print brief summary even without --report
            data = load_thread_states(args.nfs_path)
            threads = data.get("threads", {})
            by_state = {}
            for tid, entry in threads.items():
                st = entry.get("state", "NEW")
                by_state.setdefault(st, []).append(entry)

            print(f"\n{c.BOLD}Summary:{c.RESET}")
            for state in STATE_DISPLAY_ORDER:
                count = len(by_state.get(state, []))
                if count > 0:
                    print(f"  {state}: {count}")
            print(f"\n  Run with --report for full details.\n")


if __name__ == "__main__":
    main()
