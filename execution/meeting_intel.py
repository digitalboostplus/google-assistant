#!/usr/bin/env python3
"""
Meeting Intelligence
--------------------
Meeting extraction from emails + Google Calendar integration.

Features:
  1. Detect meeting requests via analysis_engine
  2. Parse proposed times with AI
  3. Check Google Calendar for conflicts
  4. Draft responses (accept/counter-propose/clarify)
  5. Pre-meeting briefing from participant thread history

Requires: calendar.readonly + calendar.events OAuth scopes
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from pathlib import Path

from execution.gmail_utils import (
    authenticate, parse_email_address, extract_sender_name,
    fetch_emails_batch, extract_body, Color, NO_COLOR,
    load_env_key, get_default_paths, get_user_email, load_json,
)
from execution.data_stores import load_contacts
from execution.logger import log_action

try:
    import google.generativeai as genai
except ImportError:
    genai = None

try:
    from googleapiclient.discovery import build as google_build
except ImportError:
    google_build = None


# ---------------------------------------------------------------------------
# Calendar Service
# ---------------------------------------------------------------------------

def get_calendar_service(credentials_path: str, token_path: str):
    """Build a Google Calendar API service.

    Uses the same credentials but requires calendar scopes.
    Token may need separate storage if scopes differ.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    cal_scopes = [
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/calendar.events",
    ]

    # Use a separate token for calendar
    cal_token_path = token_path.replace("token.json", "token_calendar.json")
    creds = None

    if os.path.exists(cal_token_path):
        creds = Credentials.from_authorized_user_file(cal_token_path, cal_scopes)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None

        if not creds:
            if not os.path.exists(credentials_path):
                print(f"[ERROR] credentials.json not found at: {credentials_path}")
                return None
            print("  Opening browser for Calendar OAuth consent...")
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, cal_scopes)
            creds = flow.run_local_server(port=0)

        with open(cal_token_path, "w") as f:
            f.write(creds.to_json())

    return google_build("calendar", "v3", credentials=creds)


# ---------------------------------------------------------------------------
# Meeting Detection
# ---------------------------------------------------------------------------

def scan_meeting_requests(service, hours: int = 24, api_key: str = None,
                          model_name: str = "gemini-2.0-flash",
                          nfs_path: str = None, c=None) -> list:
    """Scan inbox for meeting requests.

    Returns list of detected meeting requests with parsed times.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[1/4] Scanning for meeting requests (last {hours}h)...{c.RESET}")

    query = f"in:inbox newer_than:{hours}h"
    emails = fetch_emails_batch(service, query, fmt="full", c=c)

    if not emails:
        print(f"  No emails found")
        return []

    # Filter to potential meeting emails using keywords
    meeting_kws = ["meeting", "call", "schedule", "calendar", "available",
                   "zoom", "teams", "sync", "catch up", "coffee", "lunch",
                   "discuss", "appointment", "let's connect"]

    potential = []
    for email in emails:
        text = f"{email.get('subject', '')} {email.get('snippet', '')}".lower()
        if any(kw in text for kw in meeting_kws):
            potential.append(email)

    print(f"  Found {len(potential)} potential meeting request(s)")

    if not potential:
        return []

    # Parse meeting details with AI
    meetings = []
    if api_key and genai:
        meetings = _parse_meeting_details(potential, api_key, model_name, c)
    else:
        # Basic extraction without AI
        for email in potential:
            meetings.append({
                "email_id": email["id"],
                "thread_id": email.get("thread_id", ""),
                "subject": email.get("subject", ""),
                "sender": email.get("from", ""),
                "sender_name": extract_sender_name(email.get("from", "")),
                "proposed_times": [],
                "topic": email.get("subject", ""),
                "parsed_datetime": None,
                "raw_time_text": "",
            })

    return meetings


def _parse_meeting_details(emails: list, api_key: str,
                           model_name: str, c) -> list:
    """Use AI to parse meeting details from emails."""
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    meetings = []
    for email in emails:
        body = email.get("body", "")[:2000]
        subject = email.get("subject", "")

        prompt = f"""Extract meeting details from this email. Return a JSON object with:
- "proposed_times": list of strings (proposed meeting times exactly as written)
- "parsed_datetimes": list of ISO datetime strings (your best guess at actual dates/times, use current year 2026)
- "topic": string (what the meeting is about)
- "duration_minutes": number (estimated duration, default 30)

Email:
From: {email.get('from', '')}
Subject: {subject}
Body: {body}

Return ONLY valid JSON, no markdown."""

        try:
            response = model.generate_content(prompt)
            text = response.text.strip()
            if text.startswith("```"):
                text = re.sub(r"```\w*\n?", "", text).strip()
            details = json.loads(text)

            meetings.append({
                "email_id": email["id"],
                "thread_id": email.get("thread_id", ""),
                "subject": subject,
                "sender": email.get("from", ""),
                "sender_name": extract_sender_name(email.get("from", "")),
                "proposed_times": details.get("proposed_times", []),
                "parsed_datetimes": details.get("parsed_datetimes", []),
                "topic": details.get("topic", subject),
                "duration_minutes": details.get("duration_minutes", 30),
            })
        except Exception as e:
            print(f"    {c.DIM}Parse error for '{subject[:30]}': {e}{c.RESET}")
            meetings.append({
                "email_id": email["id"],
                "thread_id": email.get("thread_id", ""),
                "subject": subject,
                "sender": email.get("from", ""),
                "sender_name": extract_sender_name(email.get("from", "")),
                "proposed_times": [],
                "parsed_datetimes": [],
                "topic": subject,
                "duration_minutes": 30,
            })
        time.sleep(0.5)

    return meetings


# ---------------------------------------------------------------------------
# Conflict Detection
# ---------------------------------------------------------------------------

def check_conflicts(cal_service, meetings: list, c=None) -> list:
    """Check Google Calendar for conflicts with proposed meeting times.

    Returns meetings list with conflict info added.
    """
    if c is None:
        c = Color

    if not cal_service:
        print(f"  {c.YELLOW}Calendar service not available{c.RESET}")
        for m in meetings:
            m["conflicts"] = []
            m["has_conflict"] = False
        return meetings

    print(f"\n{c.CYAN}[2/4] Checking calendar for conflicts...{c.RESET}")

    for meeting in meetings:
        meeting["conflicts"] = []
        meeting["has_conflict"] = False

        for dt_str in meeting.get("parsed_datetimes", []):
            try:
                proposed = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                duration = meeting.get("duration_minutes", 30)
                end_time = proposed + timedelta(minutes=duration)

                # Query calendar
                events_result = cal_service.events().list(
                    calendarId="primary",
                    timeMin=proposed.isoformat(),
                    timeMax=end_time.isoformat(),
                    singleEvents=True,
                    orderBy="startTime"
                ).execute()

                events = events_result.get("items", [])
                if events:
                    meeting["has_conflict"] = True
                    for event in events:
                        meeting["conflicts"].append({
                            "event_summary": event.get("summary", "Busy"),
                            "start": event.get("start", {}).get("dateTime", ""),
                            "end": event.get("end", {}).get("dateTime", ""),
                        })
                        print(f"    {c.RED}Conflict: {event.get('summary', 'Busy')} "
                              f"at {dt_str}{c.RESET}")

            except (ValueError, TypeError):
                pass

    conflict_count = sum(1 for m in meetings if m["has_conflict"])
    print(f"  {conflict_count} meeting(s) with conflicts")

    return meetings


def get_free_slots(cal_service, date: datetime, duration_minutes: int = 30,
                   work_hours: tuple = (9, 17)) -> list:
    """Find free time slots on a given date.

    Returns list of (start, end) datetime tuples.
    """
    if not cal_service:
        return []

    start_of_day = date.replace(hour=work_hours[0], minute=0, second=0, microsecond=0)
    end_of_day = date.replace(hour=work_hours[1], minute=0, second=0, microsecond=0)

    try:
        body = {
            "timeMin": start_of_day.isoformat(),
            "timeMax": end_of_day.isoformat(),
            "items": [{"id": "primary"}],
        }
        freebusy = cal_service.freebusy().query(body=body).execute()
        busy_slots = freebusy.get("calendars", {}).get("primary", {}).get("busy", [])
    except Exception:
        return []

    # Build free slots
    free_slots = []
    current = start_of_day

    for busy in busy_slots:
        busy_start = datetime.fromisoformat(busy["start"].replace("Z", "+00:00"))
        busy_end = datetime.fromisoformat(busy["end"].replace("Z", "+00:00"))

        if (busy_start - current).total_seconds() >= duration_minutes * 60:
            free_slots.append((current, busy_start))
        current = max(current, busy_end)

    if (end_of_day - current).total_seconds() >= duration_minutes * 60:
        free_slots.append((current, end_of_day))

    return free_slots


# ---------------------------------------------------------------------------
# Response Drafting
# ---------------------------------------------------------------------------

def draft_meeting_responses(service, meetings: list, cal_service=None,
                            api_key: str = None, model_name: str = "gemini-2.0-flash",
                            dry_run: bool = False, c=None) -> int:
    """Draft responses for meeting requests.

    Accept if no conflict, counter-propose if conflict, clarify if ambiguous.
    Returns number of drafts created.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[3/4] Drafting meeting responses...{c.RESET}")

    if not api_key or not genai:
        print(f"  {c.YELLOW}Skipping (no API key){c.RESET}")
        return 0

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)
    drafts_created = 0

    for meeting in meetings:
        action = "accept"
        extra_context = ""

        if meeting.get("has_conflict"):
            action = "counter"
            # Get free slots for the proposed day
            if meeting.get("parsed_datetimes") and cal_service:
                try:
                    proposed_date = datetime.fromisoformat(
                        meeting["parsed_datetimes"][0].replace("Z", "+00:00")
                    )
                    free = get_free_slots(cal_service, proposed_date)
                    if free:
                        slots = [f"{s.strftime('%I:%M %p')}-{e.strftime('%I:%M %p')}"
                                 for s, e in free[:3]]
                        extra_context = f"Available slots: {', '.join(slots)}"
                except (ValueError, IndexError):
                    pass

        if not meeting.get("proposed_times"):
            action = "clarify"

        prompt = f"""Write a brief email response for a meeting request on behalf of Brian Acquisto.

Meeting Details:
- From: {meeting.get('sender_name', '')}
- Subject: {meeting.get('subject', '')}
- Proposed times: {', '.join(meeting.get('proposed_times', ['none specified']))}
- Topic: {meeting.get('topic', '')}

Action: {action.upper()}
{extra_context}

Instructions:
- If ACCEPT: Confirm the meeting, express enthusiasm about the topic
- If COUNTER: Mention the conflict, propose alternative times
- If CLARIFY: Ask for specific times/dates
- Keep it concise (~50 words)
- Sign off as Brian

Write ONLY the email body."""

        try:
            response = model.generate_content(prompt)
            body = response.text.strip()
        except Exception as e:
            print(f"    {c.RED}Generation failed: {e}{c.RESET}")
            continue

        name = meeting.get("sender_name", "")[:25]

        if dry_run:
            print(f"    {c.DIM}[DRY RUN] {action}: {name} — {meeting.get('subject', '')[:30]}{c.RESET}")
            continue

        # Create draft
        try:
            _, sender_email = parse_email_address(meeting.get("sender", ""))
            subject = meeting.get("subject", "")
            if not subject.lower().startswith("re:"):
                subject = f"Re: {subject}"

            mime_msg = MIMEText(body)
            mime_msg["to"] = sender_email
            mime_msg["subject"] = subject

            raw = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode()
            service.users().drafts().create(
                userId="me",
                body={"message": {"raw": raw, "threadId": meeting.get("thread_id", "")}}
            ).execute()

            print(f"    {c.GREEN}{action}: {name}{c.RESET}")
            drafts_created += 1
        except Exception as e:
            print(f"    {c.RED}Draft failed: {e}{c.RESET}")

        time.sleep(1)

    return drafts_created


# ---------------------------------------------------------------------------
# Pre-Meeting Briefing
# ---------------------------------------------------------------------------

def generate_pre_meeting_briefing(service, cal_service, api_key: str = None,
                                  model_name: str = "gemini-2.0-flash",
                                  lookahead_minutes: int = 60,
                                  nfs_path: str = None, c=None) -> str | None:
    """Generate a pre-meeting briefing for upcoming calendar events.

    Scans threads with participants for context.
    Returns briefing text or None.
    """
    if c is None:
        c = Color

    print(f"\n{c.CYAN}[4/4] Pre-meeting briefing (next {lookahead_minutes} min)...{c.RESET}")

    if not cal_service:
        print(f"  {c.YELLOW}Calendar service not available{c.RESET}")
        return None

    now = datetime.now(timezone.utc)
    later = now + timedelta(minutes=lookahead_minutes)

    try:
        events_result = cal_service.events().list(
            calendarId="primary",
            timeMin=now.isoformat(),
            timeMax=later.isoformat(),
            singleEvents=True,
            orderBy="startTime"
        ).execute()
        events = events_result.get("items", [])
    except Exception as e:
        print(f"  {c.RED}Calendar error: {e}{c.RESET}")
        return None

    if not events:
        print(f"  {c.DIM}No upcoming meetings{c.RESET}")
        return None

    briefings = []
    contacts_data = load_contacts(nfs_path)

    for event in events:
        summary = event.get("summary", "Meeting")
        start = event.get("start", {}).get("dateTime", "")
        attendees = event.get("attendees", [])

        # Get attendee emails
        participant_emails = [a.get("email", "") for a in attendees
                              if a.get("email")]

        # Pull thread context for each participant
        context_parts = []
        for email_addr in participant_emails[:3]:  # Max 3 participants
            contact = contacts_data.get("contacts", {}).get(email_addr, {})
            if contact:
                context_parts.append(
                    f"- {contact.get('display_name', email_addr)}: "
                    f"Relationship: {contact.get('relationship', 'unknown')}, "
                    f"Recent topics: {', '.join(contact.get('topics', [])[:3])}"
                )

        briefing_entry = f"Meeting: {summary} at {start}\n"
        if context_parts:
            briefing_entry += "Participants:\n" + "\n".join(context_parts)
        briefings.append(briefing_entry)

    if not briefings:
        return None

    briefing_text = "\n\n".join(briefings)

    # AI enhancement if available
    if api_key and genai:
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel(model_name)
        try:
            response = model.generate_content(
                f"Create a concise pre-meeting briefing from this context. "
                f"Include key talking points and relationship context.\n\n"
                f"{briefing_text}"
            )
            briefing_text = response.text.strip()
        except Exception:
            pass

    print(f"  Generated briefing for {len(events)} meeting(s)")
    return briefing_text


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_meeting_intel(service, hours: int = 24, api_key: str = None,
                      model_name: str = "gemini-2.0-flash",
                      nfs_path: str = None, dry_run: bool = False,
                      do_scan: bool = True, do_conflicts: bool = True,
                      do_responses: bool = True, do_briefing: bool = True,
                      credentials_path: str = None,
                      c=None) -> dict:
    """Run full meeting intelligence pipeline."""
    if c is None:
        c = Color

    results = {}

    # Try to get calendar service
    cal_service = None
    if do_conflicts or do_briefing:
        creds_path = credentials_path or get_default_paths()[0]
        token_path = get_default_paths()[1]
        try:
            cal_service = get_calendar_service(creds_path, token_path)
            if cal_service:
                print(f"  {c.GREEN}Calendar connected{c.RESET}")
        except Exception as e:
            print(f"  {c.YELLOW}Calendar not available: {e}{c.RESET}")

    # Step 1: Scan for meeting requests
    meetings = []
    if do_scan:
        meetings = scan_meeting_requests(service, hours, api_key, model_name,
                                          nfs_path, c)
        results["meetings_detected"] = len(meetings)

    # Step 2: Check conflicts
    if do_conflicts and meetings:
        meetings = check_conflicts(cal_service, meetings, c)
        results["conflicts"] = sum(1 for m in meetings if m.get("has_conflict"))

    # Step 3: Draft responses
    if do_responses and meetings:
        results["drafts_created"] = draft_meeting_responses(
            service, meetings, cal_service, api_key, model_name, dry_run, c
        )

    # Step 4: Pre-meeting briefing
    if do_briefing:
        briefing = generate_pre_meeting_briefing(
            service, cal_service, api_key, model_name, 60, nfs_path, c
        )
        results["briefing"] = briefing

    # Log
    if nfs_path and meetings:
        log_action(nfs_path, "Meeting Scan",
                   f"Detected {len(meetings)} meeting request(s)",
                   "; ".join(m.get("subject", "")[:30] for m in meetings[:5]))

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Meeting Intelligence — detect meetings, check conflicts, draft responses",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scan", action="store_true",
                        help="Scan for meeting requests")
    parser.add_argument("--check-conflicts", action="store_true",
                        help="Check calendar for conflicts")
    parser.add_argument("--draft-responses", action="store_true",
                        help="Generate meeting response drafts")
    parser.add_argument("--briefing", action="store_true",
                        help="Generate pre-meeting briefing")
    parser.add_argument("--all", action="store_true",
                        help="Run all features")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--nfs-path", type=str, default=None)
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    if args.all:
        args.scan = args.check_conflicts = args.draft_responses = args.briefing = True

    if not any([args.scan, args.check_conflicts, args.draft_responses, args.briefing]):
        parser.error("Specify --scan, --check-conflicts, --draft-responses, --briefing, or --all")

    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    print(f"\n{c.BOLD}Meeting Intelligence{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")
    if args.dry_run:
        print(f"{c.YELLOW}  DRY RUN — no drafts created{c.RESET}")

    scopes = [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
    ]
    service = authenticate(creds_path, token_path, scopes)
    print(f"  {c.GREEN}Gmail authenticated{c.RESET}")

    run_meeting_intel(
        service, args.hours, api_key, args.model,
        args.nfs_path, args.dry_run,
        args.scan, args.check_conflicts, args.draft_responses, args.briefing,
        creds_path, c
    )

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
