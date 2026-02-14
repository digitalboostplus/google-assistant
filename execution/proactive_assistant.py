#!/usr/bin/env python3
"""
Proactive Assistant
-------------------
Deadline detection, stale thread alerts, VIP monitoring,
and low-priority digest generation.

Sub-features:
  1. Deadline detection → reminders when within 24 hours
  2. Stale thread detection → threads going cold (7+ days)
  3. VIP alerts → urgent emails from VIP contacts
  4. Newsletter digest → summarized digest of low-priority emails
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
    Color, NO_COLOR, load_env_key, get_default_paths, get_user_email,
    load_json,
)
from execution.data_stores import (
    load_deadlines, save_deadlines, add_deadline,
    load_thread_states, load_contacts,
)
from execution.logger import log_action

try:
    import google.generativeai as genai
except ImportError:
    genai = None


# ---------------------------------------------------------------------------
# 1. Deadline Detection
# ---------------------------------------------------------------------------

def check_deadlines(nfs_path: str = None, service=None, api_key: str = None,
                    model_name: str = "gemini-2.0-flash", c=None) -> list:
    """Check for approaching deadlines and create reminders.

    Returns list of upcoming deadlines (within 24 hours).
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[Deadlines] Checking approaching deadlines...{c.RESET}")

    deadlines_data = load_deadlines(nfs_path)
    deadlines = deadlines_data.get("deadlines", [])

    now = datetime.now(timezone.utc)
    upcoming = []
    overdue = []

    for dl in deadlines:
        if dl.get("status") in ("passed", "dismissed"):
            continue

        dl_date_str = dl.get("deadline_date", "none")
        if dl_date_str == "none":
            continue

        try:
            dl_date = datetime.fromisoformat(dl_date_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue

        hours_until = (dl_date - now).total_seconds() / 3600

        if hours_until < 0:
            dl["status"] = "passed"
            overdue.append(dl)
        elif hours_until <= 24:
            upcoming.append(dl)
            # Create reminder draft if not already reminded
            if not dl.get("reminder_sent") and service:
                _create_deadline_reminder(service, dl, hours_until, c)
                dl["reminder_sent"] = True
                dl["status"] = "reminded"

    # Save updated statuses
    save_deadlines(deadlines_data, nfs_path)

    print(f"  Upcoming (24h): {len(upcoming)}, Overdue: {len(overdue)}")

    for dl in upcoming:
        print(f"    {c.YELLOW}⏰ {dl.get('subject', '?')[:40]}: "
              f"{dl.get('deadline_text', '?')}{c.RESET}")

    for dl in overdue:
        print(f"    {c.RED}❌ OVERDUE: {dl.get('subject', '?')[:40]}{c.RESET}")

    # Log if any urgent
    if upcoming and nfs_path:
        log_action(nfs_path, "Deadline Alert",
                   f"{len(upcoming)} deadline(s) within 24 hours",
                   "; ".join(d.get("subject", "?")[:30] for d in upcoming[:5]))

    return upcoming


def _create_deadline_reminder(service, deadline: dict, hours_until: float, c):
    """Create a reminder draft for an approaching deadline."""
    try:
        user_email = get_user_email(service)
        hours_str = f"{int(hours_until)} hours" if hours_until > 1 else "less than 1 hour"

        body = (
            f"DEADLINE REMINDER\n\n"
            f"Subject: {deadline.get('subject', '?')}\n"
            f"From: {deadline.get('sender', '?')}\n"
            f"Deadline: {deadline.get('deadline_text', '?')} "
            f"({deadline.get('deadline_date', '?')})\n"
            f"Time remaining: {hours_str}\n\n"
            f"Action needed: Review and respond to the original email."
        )

        message = MIMEText(body)
        message["to"] = user_email
        message["subject"] = f"⏰ DEADLINE: {deadline.get('subject', 'Deadline approaching')}"

        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        service.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}}
        ).execute()
        print(f"    {c.GREEN}Reminder draft created{c.RESET}")
    except Exception as e:
        print(f"    {c.RED}Reminder failed: {e}{c.RESET}")


# ---------------------------------------------------------------------------
# 2. Stale Thread Detection
# ---------------------------------------------------------------------------

def detect_stale_threads(nfs_path: str = None, stale_days: int = 7,
                         c=None) -> list:
    """Find threads that have gone cold (no activity for stale_days+).

    Returns list of stale thread entries.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[Stale Threads] Finding threads gone cold ({stale_days}+ days)...{c.RESET}")

    thread_data = load_thread_states(nfs_path)
    threads = thread_data.get("threads", {})

    stale = []
    now = datetime.now(timezone.utc)

    for thread_id, state in threads.items():
        if state.get("state") == "RESOLVED":
            continue

        days_inactive = state.get("days_since_last_activity", 0)
        if days_inactive >= stale_days:
            stale.append({
                "thread_id": thread_id,
                "subject": state.get("subject", "?"),
                "last_sender": state.get("last_sender_name", state.get("last_sender", "?")),
                "days_inactive": days_inactive,
                "state": state.get("state", "?"),
                "participants": state.get("participants", []),
            })

    stale.sort(key=lambda t: -t["days_inactive"])

    print(f"  Found {len(stale)} stale thread(s)")
    for t in stale[:10]:
        print(f"    {c.YELLOW}{t['days_inactive']}d{c.RESET}  {t['subject'][:40]}  "
              f"({t['last_sender'][:20]})")

    return stale


# ---------------------------------------------------------------------------
# 3. VIP Alerts
# ---------------------------------------------------------------------------

def check_vip_activity(service, hours: int = 12, nfs_path: str = None,
                       c=None) -> list:
    """Check for new unread emails from VIP contacts.

    Returns list of VIP email alerts.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[VIP Check] Scanning for VIP activity (last {hours}h)...{c.RESET}")

    contacts_data = load_contacts(nfs_path)
    contacts = contacts_data.get("contacts", {})

    # Get VIP emails
    vips = {email: profile for email, profile in contacts.items()
            if profile.get("is_vip")}

    if not vips:
        print(f"  {c.DIM}No VIP contacts defined{c.RESET}")
        return []

    # Fetch recent unread emails
    query = f"in:inbox is:unread newer_than:{hours}h"
    try:
        results = service.users().messages().list(
            userId="me", q=query, maxResults=100
        ).execute()
        messages = results.get("messages", [])
    except Exception:
        messages = []

    if not messages:
        print(f"  No new unread emails")
        return []

    # Check which are from VIPs
    vip_alerts = []
    for msg_ref in messages:
        try:
            msg = service.users().messages().get(
                userId="me", id=msg_ref["id"], format="metadata",
                metadataHeaders=["From", "Subject", "Date"]
            ).execute()
            headers = {h["name"].lower(): h["value"]
                       for h in msg.get("payload", {}).get("headers", [])}

            from_header = headers.get("from", "")
            _, sender_email = parse_email_address(from_header)

            if sender_email in vips:
                vip_alerts.append({
                    "email_id": msg_ref["id"],
                    "sender": sender_email,
                    "sender_name": vips[sender_email].get("display_name", sender_email),
                    "subject": headers.get("subject", "(no subject)"),
                    "date": headers.get("date", ""),
                    "importance_score": vips[sender_email].get("importance_score", 0),
                })
        except Exception:
            pass

    print(f"  Found {len(vip_alerts)} VIP email(s)")
    for alert in vip_alerts:
        print(f"    {c.YELLOW}⭐ {alert['sender_name'][:20]}: "
              f"{alert['subject'][:40]}{c.RESET}")

    # Log VIP activity
    if vip_alerts and nfs_path:
        log_action(nfs_path, "VIP Alert",
                   f"{len(vip_alerts)} VIP email(s) detected",
                   "; ".join(f"{a['sender_name']}: {a['subject'][:30]}"
                             for a in vip_alerts[:5]))

    return vip_alerts


# ---------------------------------------------------------------------------
# 4. Newsletter/Low-Priority Digest
# ---------------------------------------------------------------------------

def generate_digest(service, api_key: str = None,
                    model_name: str = "gemini-2.0-flash",
                    nfs_path: str = None, c=None) -> str:
    """Generate a digest of newsletter/learning emails.

    Returns digest text string.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[Digest] Generating newsletter digest...{c.RESET}")

    # Fetch newsletter-type emails from last 24h
    queries = [
        "in:inbox newer_than:24h label:Learning",
        "in:inbox newer_than:24h category:promotions",
        "in:inbox newer_than:24h category:updates",
    ]

    snippets = []
    for query in queries:
        try:
            results = service.users().messages().list(
                userId="me", q=query, maxResults=20
            ).execute()
            messages = results.get("messages", [])

            for msg_ref in messages[:10]:
                msg = service.users().messages().get(
                    userId="me", id=msg_ref["id"], format="metadata",
                    metadataHeaders=["From", "Subject"]
                ).execute()
                headers = {h["name"].lower(): h["value"]
                           for h in msg.get("payload", {}).get("headers", [])}
                sender = extract_sender_name(headers.get("from", ""))
                subject = headers.get("subject", "")
                snippet = msg.get("snippet", "")[:150]

                snippets.append(f"- {sender}: {subject}\n  {snippet}")
        except Exception:
            pass

    if not snippets:
        print(f"  {c.DIM}No newsletter emails to digest{c.RESET}")
        return ""

    print(f"  Collected {len(snippets)} items for digest")

    if not api_key or not genai:
        # Return raw list without AI summary
        return "Newsletter Digest:\n\n" + "\n\n".join(snippets[:15])

    # AI summary
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    prompt = f"""Summarize these newsletter/update emails into a brief digest (5-8 bullet points).
Group by topic. Highlight the most interesting or actionable items.

EMAILS:
{chr(10).join(snippets[:20])}

Write a concise, scannable digest with bullet points."""

    try:
        response = model.generate_content(prompt)
        digest = response.text.strip()
        print(f"  {c.GREEN}Digest generated{c.RESET}")
        return digest
    except Exception as e:
        print(f"  {c.RED}Digest generation failed: {e}{c.RESET}")
        return "Newsletter Digest:\n\n" + "\n\n".join(snippets[:10])


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_proactive_assistant(service, api_key: str = None,
                            model_name: str = "gemini-2.0-flash",
                            nfs_path: str = None,
                            do_deadlines: bool = True,
                            do_stale: bool = True,
                            do_vip: bool = True,
                            do_digest: bool = True,
                            c=None) -> dict:
    """Run all proactive assistant checks.

    Returns summary dict.
    """
    if c is None:
        c = Color

    results = {}

    if do_deadlines:
        results["deadlines"] = check_deadlines(nfs_path, service, api_key,
                                                model_name, c)

    if do_stale:
        results["stale_threads"] = detect_stale_threads(nfs_path, c=c)

    if do_vip:
        results["vip_alerts"] = check_vip_activity(service, nfs_path=nfs_path, c=c)

    if do_digest:
        results["digest"] = generate_digest(service, api_key, model_name,
                                            nfs_path, c)

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Proactive Assistant — deadlines, stale threads, VIP alerts, digests",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--deadlines", action="store_true",
                        help="Check for approaching deadlines")
    parser.add_argument("--stale-threads", action="store_true",
                        help="Detect stale conversations")
    parser.add_argument("--vip-check", action="store_true",
                        help="Check for VIP email activity")
    parser.add_argument("--digest", action="store_true",
                        help="Generate newsletter digest")
    parser.add_argument("--all", action="store_true",
                        help="Run all checks")
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--nfs-path", type=str, default=None)
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    if args.all:
        args.deadlines = args.stale_threads = args.vip_check = args.digest = True

    if not any([args.deadlines, args.stale_threads, args.vip_check, args.digest]):
        parser.error("Specify --deadlines, --stale-threads, --vip-check, --digest, or --all")

    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    print(f"\n{c.BOLD}Proactive Assistant{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    scopes = [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
    ]
    service = authenticate(creds_path, token_path, scopes)
    print(f"  {c.GREEN}Authenticated{c.RESET}")

    run_proactive_assistant(
        service, api_key, args.model, args.nfs_path,
        args.deadlines, args.stale_threads, args.vip_check, args.digest, c
    )

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
