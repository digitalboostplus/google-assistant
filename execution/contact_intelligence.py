#!/usr/bin/env python3
"""
Contact Intelligence System
----------------------------
Builds and maintains relationship profiles from email patterns.
Aggregates send/receive data, computes importance scores, detects VIPs,
and uses Gemini AI to infer relationship types, projects, and topics.

Output: contacts.json (via data_stores) + colored console report.

Requirements:
    pip install google-auth-oauthlib google-api-python-client google-generativeai

Setup:
    1. Enable Gmail API in Google Cloud Console
    2. Create OAuth 2.0 Desktop credentials
    3. Download credentials.json to execution/ directory
    4. Set GEMINI_API_KEY in .env or environment
"""

import argparse
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

from execution.gmail_utils import (
    authenticate,
    parse_email_address,
    extract_sender_name,
    extract_sender_domain,
    fetch_emails_batch,
    Color,
    NO_COLOR,
    load_env_key,
    get_default_paths,
    get_user_email,
)
from execution.data_stores import load_contacts, save_contacts

try:
    import google.generativeai as genai
except ImportError:
    genai = None


# ---------------------------------------------------------------------------
# Importance Score Computation
# ---------------------------------------------------------------------------

def compute_importance_score(profile: dict) -> float:
    """Deterministic weighted importance scoring (0-100).

    Weights:
        Reply rate (they reply to user):   30%
        Reply speed (faster = higher):     20%
        Interaction volume (log scale):    15%
        Recency (decays over 90 days):     15%
        Draft approval rate:               10%
        Gmail signals (starred, important): 10%
    """
    score = 0.0

    # --- Reply rate: 30% ---
    total_sent = profile.get("total_sent_to", 0)
    total_received = profile.get("total_received", 0)
    if total_sent > 0:
        # Reply rate = how often they replied after we sent
        reply_rate = min(total_received / total_sent, 1.0)
    else:
        reply_rate = 0.0
    score += reply_rate * 30.0

    # --- Reply speed: 20% ---
    avg_response = profile.get("avg_response_time_hours", None)
    if avg_response is not None and avg_response > 0:
        # Fast replies (< 1h) score near 20; slow (> 72h) score near 0
        speed_score = max(0.0, 1.0 - (avg_response / 72.0))
        score += speed_score * 20.0
    elif total_received > 0:
        # Some emails but no response time tracked — give partial credit
        score += 8.0

    # --- Interaction volume (log scale): 15% ---
    total_interactions = total_received + total_sent
    if total_interactions > 0:
        # log2 scaling: 1 email=0, 2=1, 4=2, 8=3, ... cap at ~128 emails
        vol_score = min(math.log2(total_interactions + 1) / 7.0, 1.0)
        score += vol_score * 15.0

    # --- Recency: 15% ---
    last_interaction = profile.get("last_interaction")
    if last_interaction:
        try:
            if isinstance(last_interaction, str):
                last_dt = datetime.fromisoformat(last_interaction.replace("Z", "+00:00"))
            else:
                last_dt = last_interaction
            days_ago = (datetime.now(timezone.utc) - last_dt).total_seconds() / 86400.0
            recency_score = max(0.0, 1.0 - (days_ago / 90.0))
            score += recency_score * 15.0
        except (ValueError, TypeError):
            pass

    # --- Draft approval rate: 10% ---
    drafts_approved = profile.get("drafts_approved", 0)
    drafts_total = profile.get("drafts_total", 0)
    if drafts_total > 0:
        approval_rate = drafts_approved / drafts_total
        score += approval_rate * 10.0
    elif total_sent > 2:
        # Sent emails but no draft data — give partial credit
        score += 4.0

    # --- Gmail signals: 10% ---
    starred = profile.get("starred_count", 0)
    important = profile.get("important_count", 0)
    if starred > 0:
        score += min(starred / 5.0, 1.0) * 5.0
    if important > 0:
        score += min(important / 10.0, 1.0) * 5.0

    return round(min(max(score, 0.0), 100.0), 1)


# ---------------------------------------------------------------------------
# VIP Detection
# ---------------------------------------------------------------------------

def detect_vips(contacts: dict) -> dict:
    """Mark contacts as VIP if they meet 2+ criteria.

    Criteria:
        1. Reply rate > 0.5
        2. Communication frequency weekly or more (>= 4 emails in last 30 days)
        3. 10+ emails sent to them
        4. Any starred emails from them
    """
    now = datetime.now(timezone.utc)

    for email, profile in contacts.items():
        criteria_met = 0

        # Criterion 1: Reply rate > 0.5
        total_sent = profile.get("total_sent_to", 0)
        total_received = profile.get("total_received", 0)
        if total_sent > 0:
            reply_rate = min(total_received / total_sent, 1.0)
            if reply_rate > 0.5:
                criteria_met += 1

        # Criterion 2: Weekly+ frequency (>= 4 emails in last 30 days)
        recent_count = profile.get("recent_30d_count", 0)
        if recent_count >= 4:
            criteria_met += 1

        # Criterion 3: 10+ emails sent to them
        if total_sent >= 10:
            criteria_met += 1

        # Criterion 4: Any starred emails
        if profile.get("starred_count", 0) > 0:
            criteria_met += 1

        profile["is_vip"] = criteria_met >= 2

    return contacts


# ---------------------------------------------------------------------------
# Communication Frequency
# ---------------------------------------------------------------------------

def _classify_frequency(total_emails: int, days_span: float) -> str:
    """Classify communication frequency based on email volume and time span."""
    if days_span <= 0:
        return "rare"

    emails_per_week = (total_emails / days_span) * 7.0

    if emails_per_week >= 1.0:
        return "weekly"
    elif emails_per_week >= 0.5:
        return "biweekly"
    elif emails_per_week >= 0.125:
        return "monthly"
    else:
        return "rare"


# ---------------------------------------------------------------------------
# AI Enrichment via Gemini
# ---------------------------------------------------------------------------

def enrich_contacts_with_ai(contacts: dict, api_key: str, model_name: str) -> dict:
    """Batch-enrich contacts with AI-inferred metadata.

    Sends batches of 10 contacts to Gemini to infer:
        - relationship type (client, colleague, vendor, personal, newsletter)
        - projects (extracted from subjects)
        - topic keywords
    """
    if not genai:
        print("  [WARN] google-generativeai not installed, skipping AI enrichment")
        return contacts

    if not api_key:
        print("  [WARN] No Gemini API key provided, skipping AI enrichment")
        return contacts

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    # Filter contacts worth enriching (at least 2 emails)
    enrichable = {
        email: prof for email, prof in contacts.items()
        if (prof.get("total_received", 0) + prof.get("total_sent_to", 0)) >= 2
    }

    if not enrichable:
        print("  No contacts with sufficient data for AI enrichment")
        return contacts

    emails_list = list(enrichable.keys())
    batch_size = 10
    total_batches = math.ceil(len(emails_list) / batch_size)

    print(f"  Enriching {len(emails_list)} contacts in {total_batches} batch(es)...")

    for batch_idx in range(0, len(emails_list), batch_size):
        batch_emails = emails_list[batch_idx:batch_idx + batch_size]
        batch_num = (batch_idx // batch_size) + 1

        sys.stdout.write(f"\r  AI batch {batch_num}/{total_batches}...")
        sys.stdout.flush()

        # Build prompt with contact summaries
        contact_summaries = []
        for email in batch_emails:
            prof = enrichable[email]
            subjects = prof.get("last_5_subjects", [])
            subjects_str = "; ".join(subjects[:5]) if subjects else "N/A"
            contact_summaries.append(
                f"- {email} (name: {prof.get('display_name', 'Unknown')}, "
                f"received: {prof.get('total_received', 0)}, "
                f"sent: {prof.get('total_sent_to', 0)}, "
                f"subjects: {subjects_str})"
            )

        prompt = (
            "Analyze these email contacts and return a JSON object. "
            "For each email address, infer:\n"
            "1. relationship: one of 'client', 'colleague', 'vendor', 'personal', 'newsletter'\n"
            "2. projects: list of project names extracted from subjects (empty list if none)\n"
            "3. topics: list of 2-5 topic keywords\n\n"
            "Contacts:\n" + "\n".join(contact_summaries) + "\n\n"
            "Return ONLY a JSON object with email addresses as keys, like:\n"
            '{"email@example.com": {"relationship": "client", "projects": ["ProjectX"], "topics": ["billing", "support"]}}\n'
            "No markdown, no explanation, just the JSON."
        )

        try:
            response = model.generate_content(prompt)
            response_text = response.text.strip()

            # Strip markdown code fences if present
            if response_text.startswith("```"):
                lines = response_text.split("\n")
                # Remove first and last lines (``` markers)
                lines = [l for l in lines if not l.strip().startswith("```")]
                response_text = "\n".join(lines)

            ai_data = json.loads(response_text)

            for email in batch_emails:
                if email in ai_data:
                    entry = ai_data[email]
                    contacts[email]["relationship"] = entry.get("relationship", "unknown")
                    contacts[email]["projects"] = entry.get("projects", [])
                    contacts[email]["topics"] = entry.get("topics", [])

        except (json.JSONDecodeError, ValueError) as e:
            print(f"\n  [WARN] Failed to parse AI response for batch {batch_num}: {e}")
        except Exception as e:
            print(f"\n  [WARN] AI enrichment error for batch {batch_num}: {e}")

        # Rate limiting between batches
        if batch_idx + batch_size < len(emails_list):
            time.sleep(1.0)

    print(f"\r  AI enrichment complete ({len(emails_list)} contacts)     ")
    return contacts


# ---------------------------------------------------------------------------
# Build Contact Profiles
# ---------------------------------------------------------------------------

def build_contact_profiles(
    service,
    since_date: str,
    api_key: str,
    model_name: str,
    nfs_path: str,
    c,
) -> dict:
    """Main function to build/rebuild contact profiles from email data.

    Steps:
        1. Fetch sent emails (metadata only)
        2. Fetch received emails (metadata only)
        3. Get user email for filtering
        4. Aggregate per-contact profiles
        5. Compute importance scores
        6. Auto-detect VIPs
        7. AI enrichment (relationship, projects, topics)
        8. Save to contacts.json

    Returns:
        dict of contact profiles keyed by email address
    """
    now = datetime.now(timezone.utc)
    metadata_headers = ["From", "To", "Subject", "Date"]

    # Step 1: Fetch sent emails
    print(f"\n{c.CYAN}[1/7] Fetching sent emails...{c.RESET}")
    sent_query = f"in:sent after:{since_date}"
    sent_emails = fetch_emails_batch(
        service, sent_query, fmt="metadata",
        metadata_headers=metadata_headers, c=c,
    )
    print(f"  {c.GREEN}Fetched {len(sent_emails)} sent email(s){c.RESET}")

    # Step 2: Fetch received emails
    print(f"\n{c.CYAN}[2/7] Fetching received emails...{c.RESET}")
    recv_query = f"after:{since_date} -in:sent -in:draft"
    recv_emails = fetch_emails_batch(
        service, recv_query, fmt="metadata",
        metadata_headers=metadata_headers, c=c,
    )
    print(f"  {c.GREEN}Fetched {len(recv_emails)} received email(s){c.RESET}")

    # Step 3: Get user email
    print(f"\n{c.CYAN}[3/7] Identifying user account...{c.RESET}")
    user_email = get_user_email(service)
    print(f"  User email: {c.BOLD}{user_email}{c.RESET}")

    # Step 4: Build per-contact profiles
    print(f"\n{c.CYAN}[4/7] Building contact profiles...{c.RESET}")
    contacts = {}
    thirty_days_ago = now - timedelta(days=30)

    # Process received emails — aggregate by sender
    for email in recv_emails:
        from_header = email.get("from", "")
        name, addr = parse_email_address(from_header)
        if not addr or addr == user_email:
            continue

        if addr not in contacts:
            contacts[addr] = _new_profile(addr, name)

        prof = contacts[addr]
        prof["total_received"] += 1

        # Update display name if we got a better one
        if name and (not prof["display_name"] or prof["display_name"] == addr):
            prof["display_name"] = name

        # Track subjects (keep last 5)
        subject = email.get("subject", "(no subject)")
        if subject not in prof["last_5_subjects"]:
            prof["last_5_subjects"].append(subject)
            prof["last_5_subjects"] = prof["last_5_subjects"][-5:]

        # Track dates for recency/frequency
        email_date = email.get("date")
        if email_date:
            if hasattr(email_date, "isoformat"):
                date_iso = email_date.isoformat()
            else:
                date_iso = str(email_date)
            prof["_dates"].append(email_date)

            # Update last interaction
            if not prof["last_interaction"] or email_date > _parse_dt(prof["last_interaction"]):
                prof["last_interaction"] = date_iso

            # Count recent (last 30 days)
            if email_date.tzinfo:
                compare_dt = thirty_days_ago
            else:
                compare_dt = thirty_days_ago.replace(tzinfo=None)
            if email_date >= compare_dt:
                prof["recent_30d_count"] = prof.get("recent_30d_count", 0) + 1

        # Gmail signals
        if email.get("is_starred"):
            prof["starred_count"] = prof.get("starred_count", 0) + 1
        if email.get("is_important"):
            prof["important_count"] = prof.get("important_count", 0) + 1

    # Process sent emails — track who user sends to
    for email in sent_emails:
        to_header = email.get("to", "")
        if not to_header:
            continue

        # Parse all recipients in the To field
        recipients = _parse_recipients(to_header)
        subject = email.get("subject", "(no subject)")
        email_date = email.get("date")

        for rname, raddr in recipients:
            if not raddr or raddr == user_email:
                continue

            if raddr not in contacts:
                contacts[raddr] = _new_profile(raddr, rname)

            prof = contacts[raddr]
            prof["total_sent_to"] += 1

            if rname and (not prof["display_name"] or prof["display_name"] == raddr):
                prof["display_name"] = rname

            # Track subjects from sent side too
            if subject not in prof["last_5_subjects"]:
                prof["last_5_subjects"].append(subject)
                prof["last_5_subjects"] = prof["last_5_subjects"][-5:]

            if email_date:
                prof["_dates"].append(email_date)
                if hasattr(email_date, "isoformat"):
                    date_iso = email_date.isoformat()
                else:
                    date_iso = str(email_date)

                if not prof["last_interaction"] or email_date > _parse_dt(prof["last_interaction"]):
                    prof["last_interaction"] = date_iso

    # Compute communication frequency
    for addr, prof in contacts.items():
        dates = prof.get("_dates", [])
        if len(dates) >= 2:
            sorted_dates = sorted(dates)
            first = sorted_dates[0]
            last = sorted_dates[-1]
            span_days = max((last - first).total_seconds() / 86400.0, 1.0)
            prof["communication_frequency"] = _classify_frequency(len(dates), span_days)
        elif len(dates) == 1:
            prof["communication_frequency"] = "rare"
        else:
            prof["communication_frequency"] = "rare"

        # Clean up internal tracking data
        del prof["_dates"]

    print(f"  {c.GREEN}Built {len(contacts)} contact profile(s){c.RESET}")

    # Step 5: Compute importance scores
    print(f"\n{c.CYAN}[5/7] Computing importance scores...{c.RESET}")
    for addr, prof in contacts.items():
        prof["importance_score"] = compute_importance_score(prof)
    print(f"  {c.GREEN}Scores computed{c.RESET}")

    # Step 6: Detect VIPs
    print(f"\n{c.CYAN}[6/7] Detecting VIPs...{c.RESET}")
    contacts = detect_vips(contacts)
    vip_count = sum(1 for p in contacts.values() if p.get("is_vip"))
    print(f"  {c.GREEN}Found {vip_count} VIP(s){c.RESET}")

    # Step 7: AI enrichment
    print(f"\n{c.CYAN}[7/7] AI enrichment...{c.RESET}")
    contacts = enrich_contacts_with_ai(contacts, api_key, model_name)

    return contacts


def _new_profile(email: str, display_name: str) -> dict:
    """Create a blank contact profile."""
    return {
        "email": email,
        "display_name": display_name or email,
        "importance_score": 0.0,
        "is_vip": False,
        "relationship": "unknown",
        "projects": [],
        "topics": [],
        "communication_frequency": "rare",
        "total_received": 0,
        "total_sent_to": 0,
        "avg_response_time_hours": None,
        "last_interaction": None,
        "last_5_subjects": [],
        "starred_count": 0,
        "important_count": 0,
        "recent_30d_count": 0,
        "drafts_approved": 0,
        "drafts_total": 0,
        "_dates": [],
    }


def _parse_recipients(to_header: str) -> list:
    """Parse a To/Cc header into a list of (name, email) tuples."""
    results = []
    # Split on commas, but respect quoted strings and angle brackets
    parts = re.split(r",\s*(?=[^>]*(?:<|$))", to_header)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        name, addr = parse_email_address(part)
        if addr:
            results.append((name, addr))
    return results


def _parse_dt(dt_val) -> datetime:
    """Parse a datetime value that may be a string or datetime object."""
    if isinstance(dt_val, datetime):
        return dt_val
    if isinstance(dt_val, str):
        try:
            return datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Console Report
# ---------------------------------------------------------------------------

def print_report(contacts: dict, vips_only: bool, c):
    """Print a formatted summary table of contacts by importance score."""
    print()
    print(f"{c.BOLD}{c.UNDERLINE}Contact Intelligence Report{c.RESET}")
    print(f"{c.DIM}Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{c.RESET}")
    print()

    if not contacts:
        print(f"  {c.YELLOW}No contacts found.{c.RESET}")
        return

    # Filter if VIPs only
    display = contacts
    if vips_only:
        display = {e: p for e, p in contacts.items() if p.get("is_vip")}
        if not display:
            print(f"  {c.YELLOW}No VIPs found.{c.RESET}")
            return

    # Sort by importance score descending
    sorted_contacts = sorted(
        display.items(),
        key=lambda x: x[1].get("importance_score", 0),
        reverse=True,
    )

    # Summary stats
    total = len(contacts)
    vip_count = sum(1 for p in contacts.values() if p.get("is_vip"))
    avg_score = sum(p.get("importance_score", 0) for p in contacts.values()) / max(total, 1)

    print(f"{c.BOLD}  Summary{c.RESET}")
    print(f"  {'─' * 50}")
    print(f"  Total contacts:   {c.BOLD}{total}{c.RESET}")
    print(f"  VIPs:             {c.BOLD}{c.MAGENTA}{vip_count}{c.RESET}")
    print(f"  Avg score:        {c.BOLD}{avg_score:.1f}{c.RESET}")
    print()

    # Relationship breakdown
    rel_counts = defaultdict(int)
    for p in contacts.values():
        rel_counts[p.get("relationship", "unknown")] += 1
    if rel_counts:
        print(f"  {c.DIM}Relationships:{c.RESET}", end="")
        for rel, count in sorted(rel_counts.items(), key=lambda x: -x[1]):
            print(f"  {rel}: {count}", end="")
        print()
        print()

    # Table header
    header_label = "VIP Contacts" if vips_only else "Top Contacts"
    print(f"{c.BOLD}{c.CYAN}{'━' * 90}{c.RESET}")
    print(f"{c.BOLD}{c.CYAN}  {header_label}{c.RESET}")
    print(f"{c.BOLD}{c.CYAN}{'━' * 90}{c.RESET}")
    print()

    # Column headers
    print(f"  {c.BOLD}{'Score':>5}  {'VIP':>3}  {'Name':<25}  {'Relationship':<12}  {'Recv':>5}  {'Sent':>5}  {'Freq':<10}{c.RESET}")
    print(f"  {'─' * 5}  {'─' * 3}  {'─' * 25}  {'─' * 12}  {'─' * 5}  {'─' * 5}  {'─' * 10}")

    # Show top 30 (or all VIPs)
    display_count = len(sorted_contacts) if vips_only else min(30, len(sorted_contacts))

    for email, prof in sorted_contacts[:display_count]:
        score = prof.get("importance_score", 0)
        is_vip = prof.get("is_vip", False)
        name = prof.get("display_name", email)[:25]
        rel = prof.get("relationship", "unknown")[:12]
        recv = prof.get("total_received", 0)
        sent = prof.get("total_sent_to", 0)
        freq = prof.get("communication_frequency", "rare")

        # Color-code by score
        if score >= 70:
            score_color = c.GREEN
        elif score >= 40:
            score_color = c.YELLOW
        else:
            score_color = c.DIM

        vip_str = f"{c.MAGENTA}VIP{c.RESET}" if is_vip else "   "

        print(f"  {score_color}{score:5.1f}{c.RESET}  {vip_str}  {name:<25}  {c.DIM}{rel:<12}{c.RESET}  {recv:5}  {sent:5}  {c.DIM}{freq:<10}{c.RESET}")

        # Show topics/projects on a second line for VIPs
        if is_vip:
            topics = prof.get("topics", [])
            projects = prof.get("projects", [])
            extra_parts = []
            if projects:
                extra_parts.append(f"Projects: {', '.join(projects[:3])}")
            if topics:
                extra_parts.append(f"Topics: {', '.join(topics[:4])}")
            if extra_parts:
                print(f"  {'':>5}  {'':>3}  {c.DIM}  {'  |  '.join(extra_parts)}{c.RESET}")

    if not vips_only and len(sorted_contacts) > 30:
        remaining = len(sorted_contacts) - 30
        print(f"\n  {c.DIM}... and {remaining} more contact(s){c.RESET}")

    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Contact Intelligence — Build relationship profiles from email patterns",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python execution/contact_intelligence.py --build
  python execution/contact_intelligence.py --build --since 2025-09-01
  python execution/contact_intelligence.py --report
  python execution/contact_intelligence.py --report --vips-only
  python execution/contact_intelligence.py --build --dry-run
  python execution/contact_intelligence.py --build --no-color

Setup:
  1. Enable Gmail API at https://console.cloud.google.com/
  2. Create OAuth 2.0 Client ID (Desktop app)
  3. Download credentials.json to the execution/ directory
  4. Set GEMINI_API_KEY in .env or as an environment variable
        """,
    )
    parser.add_argument("--build", action="store_true", help="Build/rebuild contact profiles")
    parser.add_argument("--since", type=str, default=None,
                        help="Start date YYYY-MM-DD (default: 6 months ago)")
    parser.add_argument("--report", action="store_true", help="Print summary report of contacts")
    parser.add_argument("--vips-only", action="store_true", help="Only show VIPs in report")
    parser.add_argument("--credentials", type=str, default=None, help="Path to credentials.json")
    parser.add_argument("--api-key", type=str, default=None, help="Gemini API key")
    parser.add_argument("--model", type=str, default="gemini-2.0-flash", help="Gemini model name")
    parser.add_argument("--nfs-path", type=str, default=None, help="NFS path for data storage")
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")
    parser.add_argument("--dry-run", action="store_true", help="Preview without saving")

    args = parser.parse_args()

    if not args.build and not args.report:
        parser.print_help()
        print("\n[ERROR] Specify --build and/or --report")
        sys.exit(1)

    c = NO_COLOR if args.no_color else Color

    # Resolve since date
    if args.since:
        since_date = args.since
    else:
        six_months_ago = datetime.now() - timedelta(days=180)
        since_date = six_months_ago.strftime("%Y-%m-%d")

    # Resolve credentials
    default_creds, default_token = get_default_paths()
    creds_path = args.credentials or default_creds
    token_path = str(Path(creds_path).parent / "token.json")

    # Resolve API key
    api_key = args.api_key or load_env_key("GEMINI_API_KEY")

    print(f"\n{c.BOLD}Contact Intelligence{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    if args.build:
        # Authenticate
        print(f"\n{c.CYAN}Authenticating...{c.RESET}")
        service = authenticate(creds_path, token_path)
        print(f"  {c.GREEN}Authenticated{c.RESET}")

        # Build profiles
        contacts = build_contact_profiles(
            service=service,
            since_date=since_date,
            api_key=api_key,
            model_name=args.model,
            nfs_path=args.nfs_path,
            c=c,
        )

        if args.dry_run:
            print(f"\n{c.YELLOW}[DRY RUN] Not saving — would write {len(contacts)} contacts{c.RESET}")
        else:
            # Save via data_stores
            data = load_contacts(args.nfs_path)
            data["contacts"] = contacts
            save_contacts(data, args.nfs_path)
            print(f"\n{c.GREEN}Saved {len(contacts)} contact(s) to contacts.json{c.RESET}")

        # Print report after build
        print_report(contacts, args.vips_only, c)

    elif args.report:
        # Load existing contacts
        data = load_contacts(args.nfs_path)
        contacts = data.get("contacts", {})
        updated_at = data.get("updated_at", "never")

        if not contacts:
            print(f"\n{c.YELLOW}No contacts found. Run --build first.{c.RESET}")
            sys.exit(0)

        print(f"\n{c.DIM}Data last updated: {updated_at}{c.RESET}")
        print_report(contacts, args.vips_only, c)

    print(f"{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
