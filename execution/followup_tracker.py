#!/usr/bin/env python3
"""
Follow-up Tracker
-----------------
Detects sent emails without replies and manages nudge chains.

Scans sent emails, identifies those awaiting replies, classifies urgency,
and generates follow-up draft emails with escalating tone.

Urgency thresholds (days):
  client_critical: 2
  business:        1
  professional:    3
  casual:          7
"""

import argparse
import base64
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from pathlib import Path

from execution.gmail_utils import (
    authenticate, parse_email_address, extract_sender_name,
    extract_body, Color, NO_COLOR, load_env_key, get_default_paths,
    get_user_email, is_automated_sender,
)
from execution.data_stores import (
    load_followups, save_followups, load_contacts,
)

try:
    import google.generativeai as genai
except ImportError:
    genai = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

URGENCY_THRESHOLDS = {
    "client_critical": 2,
    "business": 1,
    "professional": 3,
    "casual": 7,
}

AUTO_CLOSE_DAYS = 14

NUDGE_TONES = {
    1: "gentle",      # "Just checking in..."
    2: "direct",      # "Following up on this..."
    3: "final",       # "Final follow-up..."
}


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def scan_sent_for_followups(service, days: int, user_email: str,
                            nfs_path: str = None, c=None) -> list:
    """Scan sent emails and detect those awaiting replies.

    Returns list of followup entries.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[1/3] Scanning sent emails (last {days} days)...{c.RESET}")

    # Fetch sent emails
    query = f"in:sent newer_than:{days}d"
    all_ids = []
    page_token = None

    while True:
        kwargs = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token
        results = service.users().messages().list(**kwargs).execute()
        messages = results.get("messages", [])
        all_ids.extend(messages)
        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"  Found {len(all_ids)} sent messages")

    if not all_ids:
        return []

    # Load existing followups to avoid duplicates
    followups_data = load_followups(nfs_path)
    existing_threads = {f["thread_id"] for f in followups_data.get("followups", [])
                        if f.get("status") in ("waiting", "nudged")}

    # Check each sent email's thread
    awaiting = []
    checked = 0

    for msg_ref in all_ids:
        checked += 1
        if checked % 20 == 0:
            sys.stdout.write(f"\r  Checking threads {checked}/{len(all_ids)}...")
            sys.stdout.flush()

        msg_id = msg_ref["id"]
        thread_id = msg_ref.get("threadId", "")

        if thread_id in existing_threads:
            continue

        try:
            # Get the thread to see if there's a reply after our message
            thread = service.users().threads().get(
                userId="me", id=thread_id, format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date"]
            ).execute()
            messages = thread.get("messages", [])

            if len(messages) < 1:
                continue

            # Find the last message in thread
            last_msg = messages[-1]
            last_headers = {h["name"].lower(): h["value"]
                            for h in last_msg.get("payload", {}).get("headers", [])}
            last_from = last_headers.get("from", "")
            _, last_sender_email = parse_email_address(last_from)

            # If the last message is from us → awaiting reply
            if last_sender_email == user_email.lower():
                # Get our sent message details
                first_headers = {h["name"].lower(): h["value"]
                                 for h in messages[0].get("payload", {}).get("headers", [])}
                subject = first_headers.get("subject", "(no subject)")

                # Determine recipient
                to_header = last_headers.get("to", "")
                _, recipient_email = parse_email_address(to_header)

                if is_automated_sender(to_header):
                    continue

                # Calculate days waiting
                from email.utils import parsedate_to_datetime
                date_str = last_headers.get("date", "")
                try:
                    sent_date = parsedate_to_datetime(date_str)
                except Exception:
                    sent_date = datetime.now(timezone.utc) - timedelta(days=1)

                days_waiting = (datetime.now(timezone.utc) - sent_date).days

                awaiting.append({
                    "thread_id": thread_id,
                    "email_id": msg_id,
                    "subject": subject,
                    "recipient": recipient_email,
                    "recipient_name": extract_sender_name(to_header),
                    "sent_at": sent_date.isoformat(),
                    "days_waiting": days_waiting,
                    "nudge_count": 0,
                    "last_nudge_at": None,
                    "status": "waiting",
                    "message_count": len(messages),
                })

        except Exception:
            pass

        time.sleep(0.05)

    print(f"\r  Found {len(awaiting)} emails awaiting replies")
    return awaiting


def classify_followup_urgency(followup: dict, contacts_data: dict) -> str:
    """Classify the urgency of a follow-up based on recipient profile."""
    recipient = followup.get("recipient", "")
    contact = contacts_data.get("contacts", {}).get(recipient, {})

    if contact.get("is_vip"):
        relationship = contact.get("relationship", "")
        if relationship == "client":
            return "client_critical"
        return "business"

    if contact.get("importance_score", 0) > 60:
        return "business"

    if contact.get("communication_frequency") in ("weekly", "biweekly"):
        return "professional"

    return "casual"


# ---------------------------------------------------------------------------
# Nudge Generation
# ---------------------------------------------------------------------------

def generate_nudge_draft(service, followup: dict, tone: str,
                         style_db: dict, api_key: str,
                         model_name: str = "gemini-2.0-flash",
                         dry_run: bool = False, c=None) -> bool:
    """Generate and create a follow-up nudge draft."""
    if c is None:
        c = Color

    if not genai or not api_key:
        print(f"  {c.YELLOW}Skipping nudge (no API key){c.RESET}")
        return False

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    profile = style_db.get("style_profile", {})

    tone_instructions = {
        "gentle": "Write a gentle, friendly check-in. Something like 'Just wanted to circle back on this...'",
        "direct": "Write a direct but polite follow-up. Clearly state you're waiting for their response.",
        "final": "Write a final follow-up. Mention this is a final check and ask if they'd like to discuss an alternative.",
    }

    prompt = f"""Write a brief follow-up email on behalf of Brian Acquisto.

CONTEXT:
- Original subject: {followup.get('subject', '')}
- Sent to: {followup.get('recipient_name', followup.get('recipient', ''))}
- Days waiting: {followup.get('days_waiting', 0)}
- Nudge #{followup.get('nudge_count', 0) + 1}

TONE: {tone_instructions.get(tone, tone_instructions['gentle'])}

STYLE:
- Greetings: {', '.join(profile.get('common_greetings', ['Hey'])[:2])}
- Sign-offs: {', '.join(profile.get('common_signoffs', ['Thanks'])[:2])}
- Keep it to ~{min(profile.get('avg_length_words', 60), 60)} words
- Sign off as Brian

Write ONLY the email body, no subject line."""

    try:
        response = model.generate_content(prompt)
        nudge_body = response.text.strip()
    except Exception as e:
        print(f"  {c.RED}Nudge generation failed: {e}{c.RESET}")
        return False

    if dry_run:
        print(f"  {c.DIM}[DRY RUN] Would create nudge draft:{c.RESET}")
        print(f"    {nudge_body[:100]}...")
        return True

    # Create draft
    try:
        subject = followup.get("subject", "")
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        message = MIMEText(nudge_body)
        message["to"] = followup["recipient"]
        message["subject"] = subject

        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

        service.users().drafts().create(
            userId="me",
            body={
                "message": {
                    "raw": raw,
                    "threadId": followup.get("thread_id", ""),
                }
            }
        ).execute()
        return True
    except Exception as e:
        print(f"  {c.RED}Draft creation failed: {e}{c.RESET}")
        return False


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_followup_tracker(service, days: int, api_key: str = None,
                         model_name: str = "gemini-2.0-flash",
                         nfs_path: str = None, draft_nudges: bool = False,
                         dry_run: bool = False, c=None) -> dict:
    """Main follow-up tracking pipeline.

    Returns summary dict with counts.
    """
    if c is None:
        c = Color

    user_email = get_user_email(service)
    print(f"  User: {user_email}")

    # Step 1: Scan for new followups
    new_followups = scan_sent_for_followups(service, days, user_email, nfs_path, c)

    # Step 2: Classify urgency
    print(f"\n{c.CYAN}[2/3] Classifying urgency...{c.RESET}")
    contacts_data = load_contacts(nfs_path)

    for f in new_followups:
        f["urgency"] = classify_followup_urgency(f, contacts_data)

    # Merge with existing followups
    followups_data = load_followups(nfs_path)
    existing = followups_data.get("followups", [])
    existing_threads = {f["thread_id"] for f in existing}

    for f in new_followups:
        if f["thread_id"] not in existing_threads:
            existing.append(f)

    # Update days_waiting and auto-close stale ones
    now = datetime.now(timezone.utc)
    active_count = 0
    overdue_count = 0

    for f in existing:
        if f.get("status") in ("replied", "closed"):
            continue

        try:
            sent_at = datetime.fromisoformat(f["sent_at"].replace("Z", "+00:00"))
            f["days_waiting"] = (now - sent_at).days
        except (ValueError, KeyError):
            pass

        # Auto-close after 14 days
        if f.get("days_waiting", 0) >= AUTO_CLOSE_DAYS:
            f["status"] = "closed"
            continue

        active_count += 1
        threshold = URGENCY_THRESHOLDS.get(f.get("urgency", "casual"), 7)
        if f.get("days_waiting", 0) >= threshold:
            overdue_count += 1

    followups_data["followups"] = existing
    print(f"  Active: {active_count}, Overdue: {overdue_count}")

    # Step 3: Generate nudges for overdue items
    nudges_created = 0
    if draft_nudges and api_key:
        print(f"\n{c.CYAN}[3/3] Generating nudge drafts...{c.RESET}")

        # Load style DB
        style_db_path = None
        for p in [os.path.join(nfs_path or "", "email_style_db.json"),
                  str(Path(__file__).parent.parent / ".agent" / "skills" /
                      "email-organizer" / "data" / "email_style_db.json")]:
            if os.path.exists(p):
                style_db_path = p
                break

        style_db = {}
        if style_db_path:
            from execution.gmail_utils import load_json
            style_db = load_json(style_db_path, {})

        for f in existing:
            if f.get("status") in ("replied", "closed"):
                continue

            threshold = URGENCY_THRESHOLDS.get(f.get("urgency", "casual"), 7)
            if f.get("days_waiting", 0) < threshold:
                continue

            # Determine nudge tone
            nudge_num = f.get("nudge_count", 0) + 1
            if nudge_num > 3:
                continue  # Max 3 nudges

            tone = NUDGE_TONES.get(nudge_num, "gentle")
            recipient_name = f.get("recipient_name", f.get("recipient", ""))
            print(f"  {recipient_name[:25]:25s} ({f.get('days_waiting', 0)}d, {tone})")

            if generate_nudge_draft(service, f, tone, style_db, api_key,
                                    model_name, dry_run, c):
                f["nudge_count"] = nudge_num
                f["last_nudge_at"] = now.isoformat()
                f["status"] = "nudged"
                nudges_created += 1

            time.sleep(1)  # Rate limit
    else:
        print(f"\n{c.CYAN}[3/3] Skipping nudge generation{c.RESET}")

    # Save
    if not dry_run:
        save_followups(followups_data, nfs_path)

    # Print summary
    _print_followup_report(existing, c)

    return {
        "active": active_count,
        "overdue": overdue_count,
        "nudges_created": nudges_created,
        "total_tracked": len(existing),
    }


def _print_followup_report(followups: list, c):
    """Print follow-up status report."""
    active = [f for f in followups if f.get("status") in ("waiting", "nudged")]
    if not active:
        print(f"\n  {c.GREEN}No active follow-ups.{c.RESET}")
        return

    print(f"\n{c.BOLD}  Follow-up Status{c.RESET}")
    print(f"  {'─' * 60}")
    print(f"  {'Recipient':<25s} {'Subject':<25s} {'Days':>4s} {'Urgency':<15s}")
    print(f"  {'─' * 60}")

    # Sort by days_waiting descending
    active.sort(key=lambda f: -f.get("days_waiting", 0))

    for f in active[:20]:
        name = f.get("recipient_name", f.get("recipient", ""))[:23]
        subject = f.get("subject", "")[:23]
        days = f.get("days_waiting", 0)
        urgency = f.get("urgency", "casual")

        threshold = URGENCY_THRESHOLDS.get(urgency, 7)
        is_overdue = days >= threshold
        color = c.RED if is_overdue else c.YELLOW if days >= threshold - 1 else c.GREEN

        nudge_indicator = f" [{f.get('nudge_count', 0)}x]" if f.get("nudge_count", 0) > 0 else ""
        print(f"  {color}{name:<25s} {subject:<25s} {days:>4d}d {urgency:<15s}{nudge_indicator}{c.RESET}")

    if len(active) > 20:
        print(f"  {c.DIM}  ... and {len(active) - 20} more{c.RESET}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Follow-up Tracker — detect unanswered sent emails and generate nudges",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scan", action="store_true",
                        help="Scan for emails awaiting replies")
    parser.add_argument("--days", type=int, default=14,
                        help="Days to look back (default: 14)")
    parser.add_argument("--draft-nudges", action="store_true",
                        help="Generate follow-up nudge drafts for overdue items")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview without creating drafts or saving")
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--nfs-path", type=str, default=None)
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    if not args.scan:
        parser.error("Specify --scan to run follow-up tracking")

    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    print(f"\n{c.BOLD}Follow-up Tracker{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")
    if args.dry_run:
        print(f"{c.YELLOW}  DRY RUN — no changes{c.RESET}")

    scopes = [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
    ]
    service = authenticate(creds_path, token_path, scopes)
    print(f"  {c.GREEN}Authenticated{c.RESET}")

    run_followup_tracker(
        service, args.days, api_key, args.model,
        args.nfs_path, args.draft_nudges, args.dry_run, c
    )

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
