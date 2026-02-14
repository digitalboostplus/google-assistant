#!/usr/bin/env python3
"""
Adaptive Learning Engine
------------------------
Tracks user behavior patterns and adapts the email intelligence system
over time through three feedback loops:

  A. Draft Outcome Tracking — checks whether system-created drafts were
     sent as-is, edited before sending, or deleted/ignored.
  B. Sender Score Adaptation — adjusts sender importance scores based on
     draft outcomes and reply patterns.
  C. Behavior Pattern Aggregation — analyzes sent email patterns (response
     times, domain reply rates) for use by smart_triage.

Usage:
    python execution/learning_engine.py --all
    python execution/learning_engine.py --check-drafts
    python execution/learning_engine.py --update-scores
    python execution/learning_engine.py --report
"""

import argparse
import base64
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from execution.gmail_utils import (
    authenticate,
    parse_email_address,
    extract_sender_domain,
    Color,
    NO_COLOR,
    load_env_key,
    get_default_paths,
    extract_body,
)
from execution.data_stores import (
    load_draft_events,
    log_draft_event,
    load_sender_scores,
    save_sender_scores,
    update_sender_score,
)


# ---------------------------------------------------------------------------
# Text Similarity
# ---------------------------------------------------------------------------

def _text_similarity(text1: str, text2: str) -> float:
    """Simple word-overlap similarity between two texts (Jaccard index).

    Returns a float between 0.0 (no overlap) and 1.0 (identical word sets).
    """
    if not text1 and not text2:
        return 1.0
    if not text1 or not text2:
        return 0.0

    words1 = set(re.findall(r"\w+", text1.lower()))
    words2 = set(re.findall(r"\w+", text2.lower()))

    if not words1 and not words2:
        return 1.0
    if not words1 or not words2:
        return 0.0

    intersection = words1 & words2
    union = words1 | words2
    return len(intersection) / len(union)


# ---------------------------------------------------------------------------
# Helper: Extract body text from a draft or message
# ---------------------------------------------------------------------------

def _get_message_body(service, msg_id: str) -> str:
    """Fetch the full message and extract its plain-text body."""
    try:
        msg = service.users().messages().get(
            userId="me", id=msg_id, format="full"
        ).execute()
        return extract_body(msg.get("payload", {}))
    except Exception:
        return ""


def _get_draft_body(service, draft_id: str) -> str:
    """Fetch a draft and extract its plain-text body."""
    try:
        draft = service.users().drafts().get(
            userId="me", id=draft_id, format="full"
        ).execute()
        message = draft.get("message", {})
        return extract_body(message.get("payload", {}))
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# A. Draft Outcome Tracking
# ---------------------------------------------------------------------------

def check_draft_outcomes(service, nfs_path: str = None, c=None) -> dict:
    """Track what happened to system-created drafts.

    Cross-references current drafts and recently sent emails against the
    draft_tracker.jsonl log to determine outcomes:
      - sent_as_is: draft was sent with <=20% word changes
      - edited: draft was sent but significantly modified
      - deleted: draft was logged >48h ago but never sent and no longer
        exists as a draft
      - pending: draft still exists and hasn't been sent yet

    Returns:
        dict with counts: {sent_as_is, edited, deleted, pending}
    """
    if c is None:
        c = NO_COLOR

    print(f"\n{c.BOLD}{c.CYAN}--- Draft Outcome Tracking ---{c.RESET}")

    # Load existing draft events from the tracker log
    events = load_draft_events(nfs_path, last_n=500)
    if not events:
        print(f"  {c.DIM}No draft events found in tracker.{c.RESET}")
        return {"sent_as_is": 0, "edited": 0, "deleted": 0, "pending": 0}

    # Build a map of tracked drafts that were created by our system
    # Key: thread_id, Value: list of event dicts
    created_events = {}
    resolved_thread_ids = set()
    for ev in events:
        action = ev.get("action", "")
        tid = ev.get("thread_id", "")
        if action == "created" and tid:
            created_events.setdefault(tid, []).append(ev)
        elif action in ("sent_as_is", "edited", "deleted"):
            resolved_thread_ids.add(tid)

    # Filter to only unresolved drafts
    unresolved = {
        tid: evs for tid, evs in created_events.items()
        if tid not in resolved_thread_ids
    }

    if not unresolved:
        print(f"  {c.DIM}No unresolved drafts to check.{c.RESET}")
        return {"sent_as_is": 0, "edited": 0, "deleted": 0, "pending": 0}

    print(f"  Checking {len(unresolved)} unresolved draft(s)...")

    # Step 1: List all current drafts (paginated)
    print(f"  {c.DIM}Listing current drafts...{c.RESET}")
    current_draft_threads = {}  # thread_id -> draft info
    current_draft_ids = set()
    page_token = None

    while True:
        kwargs = {"userId": "me"}
        if page_token:
            kwargs["pageToken"] = page_token
        try:
            result = service.users().drafts().list(**kwargs).execute()
        except Exception as e:
            print(f"  {c.RED}Error listing drafts: {e}{c.RESET}")
            break

        for d in result.get("drafts", []):
            draft_id = d.get("id", "")
            msg = d.get("message", {})
            tid = msg.get("threadId", "")
            current_draft_ids.add(draft_id)
            if tid:
                current_draft_threads[tid] = {
                    "draft_id": draft_id,
                    "message_id": msg.get("id", ""),
                }

        page_token = result.get("nextPageToken")
        if not page_token:
            break
        time.sleep(0.1)

    print(f"  Found {len(current_draft_ids)} active draft(s)")

    # Step 2: List recently sent emails (last 48h)
    print(f"  {c.DIM}Listing sent emails (last 48h)...{c.RESET}")
    sent_by_thread = {}  # thread_id -> list of sent message ids
    page_token = None

    while True:
        kwargs = {
            "userId": "me",
            "q": "in:sent newer_than:2d",
            "maxResults": 200,
        }
        if page_token:
            kwargs["pageToken"] = page_token
        try:
            result = service.users().messages().list(**kwargs).execute()
        except Exception as e:
            print(f"  {c.RED}Error listing sent emails: {e}{c.RESET}")
            break

        for m in result.get("messages", []):
            msg_id = m["id"]
            tid = m.get("threadId", "")
            # Fetch metadata for the thread_id if not present
            if not tid:
                try:
                    meta = service.users().messages().get(
                        userId="me", id=msg_id, format="metadata",
                        metadataHeaders=["From", "To", "Subject", "Date"]
                    ).execute()
                    tid = meta.get("threadId", "")
                    time.sleep(0.1)
                except Exception:
                    continue
            if tid:
                sent_by_thread.setdefault(tid, []).append(msg_id)

        page_token = result.get("nextPageToken")
        if not page_token:
            break
        time.sleep(0.1)

    print(f"  Found {sum(len(v) for v in sent_by_thread.values())} sent message(s)")

    # Step 3: Cross-reference
    counts = {"sent_as_is": 0, "edited": 0, "deleted": 0, "pending": 0}
    now = datetime.now(timezone.utc)

    for tid, evs in unresolved.items():
        latest_ev = evs[-1]  # most recent creation event for this thread
        draft_id = latest_ev.get("draft_id", "")
        sender_email = latest_ev.get("sender_email", "")
        subject = latest_ev.get("subject", "")

        created_at_str = latest_ev.get("created_at") or latest_ev.get("logged_at", "")
        try:
            created_at = datetime.fromisoformat(created_at_str)
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            created_at = now - timedelta(hours=1)

        age_hours = (now - created_at).total_seconds() / 3600

        if tid in sent_by_thread:
            # Draft's thread has a sent message — determine if edited
            sent_msg_ids = sent_by_thread[tid]
            # Compare draft body to sent body
            draft_body = ""
            if draft_id and draft_id in current_draft_ids:
                # Draft still exists (rare edge: sent AND draft still present)
                draft_body = _get_draft_body(service, draft_id)
                time.sleep(0.1)
            elif draft_id:
                # Draft was consumed (sent) — try to get the original body
                # from the event if stored, otherwise skip body comparison
                draft_body = latest_ev.get("draft_body", "")

            # Get the sent message body
            sent_body = ""
            if sent_msg_ids:
                sent_body = _get_message_body(service, sent_msg_ids[0])
                time.sleep(0.1)

            if draft_body and sent_body:
                similarity = _text_similarity(draft_body, sent_body)
                if similarity > 0.8:
                    outcome = "sent_as_is"
                    counts["sent_as_is"] += 1
                else:
                    outcome = "edited"
                    counts["edited"] += 1
            else:
                # Can't compare bodies — assume edited (conservative)
                outcome = "edited"
                counts["edited"] += 1

            print(f"  {c.GREEN}[{outcome.upper()}]{c.RESET} {subject[:60]}")
            log_draft_event({
                "thread_id": tid,
                "draft_id": draft_id,
                "sender_email": sender_email,
                "subject": subject,
                "action": outcome,
                "resolved_at": now.isoformat(),
            }, nfs_path)

        elif age_hours > 48 and tid not in current_draft_threads:
            # Draft created >48h ago, not sent, not in current drafts -> deleted
            counts["deleted"] += 1
            print(f"  {c.RED}[DELETED]{c.RESET} {subject[:60]}")
            log_draft_event({
                "thread_id": tid,
                "draft_id": draft_id,
                "sender_email": sender_email,
                "subject": subject,
                "action": "deleted",
                "resolved_at": now.isoformat(),
            }, nfs_path)

        else:
            # Still pending
            counts["pending"] += 1
            print(f"  {c.DIM}[PENDING]{c.RESET} {subject[:60]}")

    print(f"\n  {c.BOLD}Results:{c.RESET} "
          f"{c.GREEN}{counts['sent_as_is']} sent as-is{c.RESET}, "
          f"{c.YELLOW}{counts['edited']} edited{c.RESET}, "
          f"{c.RED}{counts['deleted']} deleted{c.RESET}, "
          f"{c.DIM}{counts['pending']} pending{c.RESET}")

    return counts


# ---------------------------------------------------------------------------
# B. Sender Score Adaptation
# ---------------------------------------------------------------------------

def update_scores(service, nfs_path: str = None, c=None) -> int:
    """Adapt sender scores based on draft outcomes and reply patterns.

    Score adjustments:
      - Draft sent as-is:    +5
      - Draft edited & sent: +2
      - Draft deleted:       -3
      - Quick reply (<1h):   +3
      - Same-day reply:      +1
      - Ignored (>48h):      -1

    Returns:
        Number of sender scores updated.
    """
    if c is None:
        c = NO_COLOR

    print(f"\n{c.BOLD}{c.CYAN}--- Sender Score Adaptation ---{c.RESET}")

    updated_senders = set()

    # --- Part 1: Process draft events ---
    events = load_draft_events(nfs_path, last_n=500)
    draft_adjustments = defaultdict(float)

    # Find events that represent outcomes (not just "created")
    for ev in events:
        action = ev.get("action", "")
        sender = ev.get("sender_email", "")
        if not sender:
            continue

        if action == "sent_as_is":
            draft_adjustments[sender] += 5
        elif action == "edited":
            draft_adjustments[sender] += 2
        elif action == "deleted":
            draft_adjustments[sender] -= 3

    if draft_adjustments:
        print(f"  Processing {len(draft_adjustments)} sender(s) from draft outcomes...")
        scores_data = load_sender_scores(nfs_path)

        for sender, adj in draft_adjustments.items():
            entry = scores_data["scores"].get(sender, {})
            current_score = entry.get("score", 50.0)
            new_score = max(0.0, min(100.0, current_score + adj))

            # Update draft-specific counters
            approved = entry.get("draft_approved_count", 0)
            rejected = entry.get("draft_rejected_count", 0)

            for ev in events:
                if ev.get("sender_email") == sender:
                    a = ev.get("action", "")
                    if a in ("sent_as_is", "edited"):
                        approved += 1
                    elif a == "deleted":
                        rejected += 1

            update_sender_score(sender, {
                "score": new_score,
                "draft_approved_count": approved,
                "draft_rejected_count": rejected,
            }, nfs_path)
            updated_senders.add(sender)

            direction = f"{c.GREEN}+{adj}{c.RESET}" if adj >= 0 else f"{c.RED}{adj}{c.RESET}"
            print(f"  {sender[:40]:40s}  {direction}  -> {new_score:.0f}")

    # --- Part 2: Analyze reply patterns from sent emails ---
    print(f"\n  {c.DIM}Analyzing reply patterns...{c.RESET}")

    # Fetch sent emails from last 7 days
    sent_msgs = []
    page_token = None
    while True:
        kwargs = {
            "userId": "me",
            "q": "in:sent newer_than:7d",
            "maxResults": 200,
        }
        if page_token:
            kwargs["pageToken"] = page_token
        try:
            result = service.users().messages().list(**kwargs).execute()
        except Exception as e:
            print(f"  {c.RED}Error fetching sent emails: {e}{c.RESET}")
            break

        for m in result.get("messages", []):
            sent_msgs.append(m)

        page_token = result.get("nextPageToken")
        if not page_token:
            break
        time.sleep(0.1)

    print(f"  Found {len(sent_msgs)} sent message(s) from last 7 days")

    # For each sent message, find the original inbound message in the same thread
    # to compute response time
    reply_adjustments = defaultdict(float)
    processed_threads = set()

    for m in sent_msgs:
        msg_id = m["id"]
        tid = m.get("threadId", "")
        if not tid or tid in processed_threads:
            continue
        processed_threads.add(tid)

        # Get metadata for the sent message
        try:
            sent_meta = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        sent_date_str = ""
        sent_to = ""
        for h in sent_meta.get("payload", {}).get("headers", []):
            if h["name"].lower() == "date":
                sent_date_str = h["value"]
            elif h["name"].lower() == "to":
                sent_to = h["value"]

        if not sent_date_str:
            continue

        try:
            from email.utils import parsedate_to_datetime
            sent_date = parsedate_to_datetime(sent_date_str)
        except Exception:
            continue

        # Get the thread to find the inbound message we were replying to
        try:
            thread = service.users().threads().get(
                userId="me", id=tid, format="metadata",
                metadataHeaders=["From", "To", "Date"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        # Find the most recent inbound message before our reply
        user_email = ""
        try:
            from execution.gmail_utils import get_user_email
            user_email = get_user_email(service)
        except Exception:
            pass

        inbound_date = None
        inbound_sender = ""

        for tmsg in reversed(thread.get("messages", [])):
            if tmsg["id"] == msg_id:
                continue  # skip our own sent message
            msg_from = ""
            msg_date_str = ""
            for h in tmsg.get("payload", {}).get("headers", []):
                if h["name"].lower() == "from":
                    msg_from = h["value"]
                elif h["name"].lower() == "date":
                    msg_date_str = h["value"]

            if not msg_from:
                continue

            _, from_addr = parse_email_address(msg_from)
            if user_email and from_addr == user_email.lower():
                continue  # skip our own messages

            if not msg_date_str:
                continue

            try:
                msg_date = parsedate_to_datetime(msg_date_str)
            except Exception:
                continue

            # This is an inbound message before our reply
            if msg_date < sent_date:
                inbound_date = msg_date
                inbound_sender = from_addr
                break

        if inbound_date and inbound_sender:
            delta_hours = (sent_date - inbound_date).total_seconds() / 3600
            if delta_hours < 1:
                reply_adjustments[inbound_sender] += 3
            elif delta_hours < 24:
                reply_adjustments[inbound_sender] += 1

    # Check for ignored emails (received >48h ago, in same thread, no reply)
    print(f"  {c.DIM}Checking for ignored senders...{c.RESET}")
    try:
        inbox_result = service.users().messages().list(
            userId="me", q="in:inbox older_than:2d newer_than:7d",
            maxResults=200,
        ).execute()
        time.sleep(0.1)
    except Exception:
        inbox_result = {}

    inbox_msgs = inbox_result.get("messages", [])
    replied_threads = processed_threads  # threads we've already identified as replied-to

    for m in inbox_msgs:
        tid = m.get("threadId", "")
        if tid in replied_threads:
            continue  # already replied
        msg_id = m["id"]
        try:
            meta = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        msg_from = ""
        for h in meta.get("payload", {}).get("headers", []):
            if h["name"].lower() == "from":
                msg_from = h["value"]

        if msg_from:
            _, sender_addr = parse_email_address(msg_from)
            if sender_addr:
                reply_adjustments[sender_addr] -= 1

    # Apply reply-based adjustments
    if reply_adjustments:
        print(f"  Applying reply-pattern adjustments for {len(reply_adjustments)} sender(s)...")
        scores_data = load_sender_scores(nfs_path)

        for sender, adj in reply_adjustments.items():
            entry = scores_data["scores"].get(sender, {})
            current_score = entry.get("score", 50.0)
            new_score = max(0.0, min(100.0, current_score + adj))

            replied_count = entry.get("replied_count", 0)
            ignored_count = entry.get("ignored_count", 0)

            if adj > 0:
                replied_count += 1
            elif adj < 0:
                ignored_count += 1

            total = replied_count + ignored_count
            reply_rate = replied_count / total if total > 0 else 0.0

            update_sender_score(sender, {
                "score": new_score,
                "replied_count": replied_count,
                "ignored_count": ignored_count,
                "reply_rate": reply_rate,
            }, nfs_path)
            updated_senders.add(sender)

            direction = f"{c.GREEN}+{adj}{c.RESET}" if adj >= 0 else f"{c.RED}{adj}{c.RESET}"
            print(f"  {sender[:40]:40s}  {direction}  -> {new_score:.0f}")

    total_updated = len(updated_senders)
    print(f"\n  {c.BOLD}Updated {total_updated} sender score(s).{c.RESET}")
    return total_updated


# ---------------------------------------------------------------------------
# C. Behavior Pattern Aggregation
# ---------------------------------------------------------------------------

def aggregate_patterns(service, nfs_path: str = None, c=None) -> dict:
    """Analyze sent emails for behavioral patterns.

    Computes:
      - response_times_by_hour: dict mapping hour (0-23) to list of
        response times in minutes
      - response_rates_by_domain: dict mapping domain to {replied, ignored, rate}
      - always_reply_domains: list of domains with 100% reply rate (min 3 msgs)
      - always_ignore_domains: list of domains with 0% reply rate (min 3 msgs)

    Returns:
        Patterns dict for use by smart_triage.
    """
    if c is None:
        c = NO_COLOR

    print(f"\n{c.BOLD}{c.CYAN}--- Behavior Pattern Aggregation ---{c.RESET}")

    patterns = {
        "response_times_by_hour": defaultdict(list),
        "response_rates_by_domain": defaultdict(lambda: {"replied": 0, "ignored": 0}),
        "always_reply_domains": [],
        "always_ignore_domains": [],
    }

    # Get user email
    user_email = ""
    try:
        from execution.gmail_utils import get_user_email
        user_email = get_user_email(service)
    except Exception:
        pass

    # Fetch sent messages from last 30 days
    print(f"  {c.DIM}Fetching sent emails (last 30d)...{c.RESET}")
    sent_msgs = []
    page_token = None

    while True:
        kwargs = {
            "userId": "me",
            "q": "in:sent newer_than:30d",
            "maxResults": 500,
        }
        if page_token:
            kwargs["pageToken"] = page_token
        try:
            result = service.users().messages().list(**kwargs).execute()
        except Exception as e:
            print(f"  {c.RED}Error: {e}{c.RESET}")
            break

        for m in result.get("messages", []):
            sent_msgs.append(m)

        page_token = result.get("nextPageToken")
        if not page_token:
            break
        time.sleep(0.1)

    print(f"  Found {len(sent_msgs)} sent message(s)")

    # For each sent message, try to find the inbound message it replies to
    processed_threads = set()
    replied_domains = defaultdict(int)

    for idx, m in enumerate(sent_msgs):
        tid = m.get("threadId", "")
        if not tid or tid in processed_threads:
            continue
        processed_threads.add(tid)

        if idx % 50 == 0 and idx > 0:
            sys.stdout.write(f"\r  Processing thread {idx}/{len(sent_msgs)}...")
            sys.stdout.flush()

        msg_id = m["id"]
        try:
            sent_meta = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        sent_date_str = ""
        for h in sent_meta.get("payload", {}).get("headers", []):
            if h["name"].lower() == "date":
                sent_date_str = h["value"]

        if not sent_date_str:
            continue

        try:
            from email.utils import parsedate_to_datetime
            sent_date = parsedate_to_datetime(sent_date_str)
        except Exception:
            continue

        # Get thread to find the inbound message
        try:
            thread = service.users().threads().get(
                userId="me", id=tid, format="metadata",
                metadataHeaders=["From", "Date"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        for tmsg in reversed(thread.get("messages", [])):
            if tmsg["id"] == msg_id:
                continue

            msg_from = ""
            msg_date_str = ""
            for h in tmsg.get("payload", {}).get("headers", []):
                if h["name"].lower() == "from":
                    msg_from = h["value"]
                elif h["name"].lower() == "date":
                    msg_date_str = h["value"]

            if not msg_from or not msg_date_str:
                continue

            _, from_addr = parse_email_address(msg_from)
            if user_email and from_addr == user_email.lower():
                continue

            try:
                msg_date = parsedate_to_datetime(msg_date_str)
            except Exception:
                continue

            if msg_date < sent_date:
                delta_minutes = (sent_date - msg_date).total_seconds() / 60
                hour = sent_date.hour
                patterns["response_times_by_hour"][hour].append(delta_minutes)

                domain = extract_sender_domain(msg_from)
                replied_domains[domain] += 1
                patterns["response_rates_by_domain"][domain]["replied"] += 1
                break

    # Check ignored emails (inbox, older than 2 days, no reply in 30d window)
    print(f"\n  {c.DIM}Checking ignored patterns...{c.RESET}")
    try:
        inbox_result = service.users().messages().list(
            userId="me", q="in:inbox older_than:2d newer_than:30d",
            maxResults=500,
        ).execute()
        time.sleep(0.1)
    except Exception:
        inbox_result = {}

    for m in inbox_result.get("messages", []):
        tid = m.get("threadId", "")
        if tid in processed_threads:
            continue  # already accounted for

        msg_id = m["id"]
        try:
            meta = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From"]
            ).execute()
            time.sleep(0.1)
        except Exception:
            continue

        msg_from = ""
        for h in meta.get("payload", {}).get("headers", []):
            if h["name"].lower() == "from":
                msg_from = h["value"]

        if msg_from:
            domain = extract_sender_domain(msg_from)
            patterns["response_rates_by_domain"][domain]["ignored"] += 1

    # Compute domain reply rates and identify always-reply / always-ignore
    for domain, counts in patterns["response_rates_by_domain"].items():
        total = counts["replied"] + counts["ignored"]
        if total > 0:
            counts["rate"] = counts["replied"] / total
        else:
            counts["rate"] = 0.0

        if total >= 3:
            if counts["rate"] == 1.0:
                patterns["always_reply_domains"].append(domain)
            elif counts["rate"] == 0.0:
                patterns["always_ignore_domains"].append(domain)

    # Convert defaultdicts to regular dicts for serialization
    patterns["response_times_by_hour"] = dict(patterns["response_times_by_hour"])
    patterns["response_rates_by_domain"] = dict(patterns["response_rates_by_domain"])

    # Print summary
    print(f"\n  {c.BOLD}Pattern Summary:{c.RESET}")
    print(f"  Threads analyzed:       {len(processed_threads)}")
    print(f"  Domains interacted:     {len(patterns['response_rates_by_domain'])}")
    print(f"  Always-reply domains:   {len(patterns['always_reply_domains'])}")
    print(f"  Always-ignore domains:  {len(patterns['always_ignore_domains'])}")

    if patterns["response_times_by_hour"]:
        # Find peak response hours
        avg_by_hour = {}
        for hour, times in patterns["response_times_by_hour"].items():
            avg_by_hour[hour] = sum(times) / len(times)
        fastest_hour = min(avg_by_hour, key=avg_by_hour.get)
        print(f"  Fastest response hour:  {fastest_hour}:00 "
              f"(avg {avg_by_hour[fastest_hour]:.0f} min)")

    return patterns


# ---------------------------------------------------------------------------
# Report Generation
# ---------------------------------------------------------------------------

def generate_report(nfs_path: str = None, c=None):
    """Print a comprehensive learning report.

    Covers:
      - Draft tracking statistics (sent rate, edit rate, delete rate)
      - Top 10 senders by score
      - Always-reply vs always-ignore domains
      - Response time patterns
    """
    if c is None:
        c = NO_COLOR

    print(f"\n{c.BOLD}{c.CYAN}{'=' * 60}{c.RESET}")
    print(f"{c.BOLD}{c.CYAN}  LEARNING ENGINE REPORT{c.RESET}")
    print(f"{c.BOLD}{c.CYAN}{'=' * 60}{c.RESET}")

    # --- Draft Statistics ---
    print(f"\n{c.BOLD}Draft Tracking Statistics{c.RESET}")
    print(f"{c.DIM}{'-' * 40}{c.RESET}")

    events = load_draft_events(nfs_path, last_n=1000)
    if not events:
        print(f"  {c.DIM}No draft events recorded yet.{c.RESET}")
    else:
        total_created = 0
        sent_as_is = 0
        edited = 0
        deleted = 0

        for ev in events:
            action = ev.get("action", "")
            if action == "created":
                total_created += 1
            elif action == "sent_as_is":
                sent_as_is += 1
            elif action == "edited":
                edited += 1
            elif action == "deleted":
                deleted += 1

        total_resolved = sent_as_is + edited + deleted
        print(f"  Total drafts created:  {total_created}")
        print(f"  Total resolved:        {total_resolved}")

        if total_resolved > 0:
            sent_rate = (sent_as_is / total_resolved) * 100
            edit_rate = (edited / total_resolved) * 100
            del_rate = (deleted / total_resolved) * 100
            print(f"  Sent as-is:            {sent_as_is} ({c.GREEN}{sent_rate:.1f}%{c.RESET})")
            print(f"  Edited then sent:      {edited} ({c.YELLOW}{edit_rate:.1f}%{c.RESET})")
            print(f"  Deleted/ignored:       {deleted} ({c.RED}{del_rate:.1f}%{c.RESET})")
        else:
            print(f"  {c.DIM}No resolved outcomes yet.{c.RESET}")

    # --- Sender Scores ---
    print(f"\n{c.BOLD}Top 10 Senders by Score{c.RESET}")
    print(f"{c.DIM}{'-' * 40}{c.RESET}")

    scores_data = load_sender_scores(nfs_path)
    scores = scores_data.get("scores", {})

    if not scores:
        print(f"  {c.DIM}No sender scores recorded yet.{c.RESET}")
    else:
        sorted_senders = sorted(
            scores.items(), key=lambda x: x[1].get("score", 0), reverse=True
        )
        for i, (email, data) in enumerate(sorted_senders[:10], 1):
            score = data.get("score", 0)
            reply_rate = data.get("reply_rate", 0) * 100
            replied = data.get("replied_count", 0)
            ignored = data.get("ignored_count", 0)

            # Color the score
            if score >= 70:
                score_str = f"{c.GREEN}{score:.0f}{c.RESET}"
            elif score >= 40:
                score_str = f"{c.YELLOW}{score:.0f}{c.RESET}"
            else:
                score_str = f"{c.RED}{score:.0f}{c.RESET}"

            print(f"  {i:2d}. {email[:35]:35s}  score={score_str}  "
                  f"reply={reply_rate:.0f}%  ({replied}R/{ignored}I)")

    # --- Domain Analysis ---
    print(f"\n{c.BOLD}Domain Reply Patterns{c.RESET}")
    print(f"{c.DIM}{'-' * 40}{c.RESET}")

    # Aggregate domain stats from sender scores
    domain_stats = defaultdict(lambda: {"replied": 0, "ignored": 0})
    for email, data in scores.items():
        domain = email.split("@")[1] if "@" in email else "unknown"
        domain_stats[domain]["replied"] += data.get("replied_count", 0)
        domain_stats[domain]["ignored"] += data.get("ignored_count", 0)

    always_reply = []
    always_ignore = []

    for domain, stats in domain_stats.items():
        total = stats["replied"] + stats["ignored"]
        if total >= 3:
            rate = stats["replied"] / total
            if rate == 1.0:
                always_reply.append(domain)
            elif rate == 0.0:
                always_ignore.append(domain)

    if always_reply:
        print(f"  {c.GREEN}Always replied to:{c.RESET}")
        for d in sorted(always_reply):
            print(f"    - {d}")
    else:
        print(f"  {c.DIM}No always-reply domains found (need 3+ interactions).{c.RESET}")

    if always_ignore:
        print(f"  {c.RED}Always ignored:{c.RESET}")
        for d in sorted(always_ignore):
            print(f"    - {d}")
    else:
        print(f"  {c.DIM}No always-ignore domains found (need 3+ interactions).{c.RESET}")

    # --- Response Time Patterns ---
    print(f"\n{c.BOLD}Response Time by Hour{c.RESET}")
    print(f"{c.DIM}{'-' * 40}{c.RESET}")

    # Check if we have any response time data from draft events
    # (This is best populated after running aggregate_patterns, but we
    #  show what we can from sender scores alone)
    has_time_data = False
    for email, data in scores.items():
        if data.get("avg_reply_speed_hours", 0) > 0:
            has_time_data = True
            break

    if has_time_data:
        # Group by speed buckets
        fast = []    # < 1h
        medium = []  # 1-4h
        slow = []    # > 4h
        for email, data in scores.items():
            speed = data.get("avg_reply_speed_hours", 0)
            if speed <= 0:
                continue
            elif speed < 1:
                fast.append(email)
            elif speed < 4:
                medium.append(email)
            else:
                slow.append(email)

        print(f"  {c.GREEN}< 1 hour:{c.RESET}  {len(fast)} sender(s)")
        print(f"  {c.YELLOW}1-4 hours:{c.RESET} {len(medium)} sender(s)")
        print(f"  {c.RED}> 4 hours:{c.RESET} {len(slow)} sender(s)")
    else:
        print(f"  {c.DIM}No response time data yet. Run --all to populate.{c.RESET}")

    print(f"\n{c.BOLD}{c.CYAN}{'=' * 60}{c.RESET}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Adaptive Learning Engine — tracks email behavior and adapts over time"
    )
    parser.add_argument("--check-drafts", action="store_true",
                        help="Run draft outcome tracking (Loop A)")
    parser.add_argument("--update-scores", action="store_true",
                        help="Run sender score adaptation (Loop B)")
    parser.add_argument("--report", action="store_true",
                        help="Print learning report")
    parser.add_argument("--all", action="store_true",
                        help="Run all feedback loops")
    parser.add_argument("--credentials", type=str, default=None,
                        help="Path to OAuth credentials.json")
    parser.add_argument("--nfs-path", type=str, default=None,
                        help="NFS mount path for data storage")
    parser.add_argument("--no-color", action="store_true",
                        help="Disable colored output")

    args = parser.parse_args()

    # Validate: at least one action required
    if not any([args.check_drafts, args.update_scores, args.report, args.all]):
        parser.print_help()
        sys.exit(1)

    # Color setup
    c = NO_COLOR if args.no_color else Color

    # Report does not require Gmail authentication
    if args.report and not any([args.check_drafts, args.update_scores, args.all]):
        generate_report(args.nfs_path, c)
        return

    # Authenticate
    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    print(f"{c.BOLD}Authenticating with Gmail...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}Authenticated.{c.RESET}")

    # Run requested loops
    if args.all or args.check_drafts:
        check_draft_outcomes(service, args.nfs_path, c)

    if args.all or args.update_scores:
        update_scores(service, args.nfs_path, c)

    if args.all or args.report:
        generate_report(args.nfs_path, c)

    print(f"\n{c.GREEN}{c.BOLD}Learning engine complete.{c.RESET}")


if __name__ == "__main__":
    main()
