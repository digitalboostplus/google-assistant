#!/usr/bin/env python3
"""
Gmail Review Script
-------------------
Connects to Gmail via the Google API, fetches recent emails,
and produces a categorized, prioritized report with summaries
and extracted action items.

Output: colored console report + markdown file.

Requirements:
    pip install google-auth-oauthlib google-api-python-client

Setup:
    1. Enable Gmail API in Google Cloud Console
    2. Create OAuth 2.0 Desktop credentials
    3. Download credentials.json to this directory
"""

import argparse
import base64
import html
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Google API imports
# ---------------------------------------------------------------------------
try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
except ImportError:
    print("\n[ERROR] Missing dependencies. Install them with:")
    print("  pip install google-auth-oauthlib google-api-python-client\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

URGENCY_KEYWORDS = [
    "urgent", "asap", "action required", "critical", "deadline",
    "immediately", "time-sensitive", "important", "priority",
    "emergency", "escalation", "escalated",
]

RESPONSE_KEYWORDS = [
    "please reply", "can you", "could you", "let me know",
    "your thoughts", "your feedback", "get back to me",
    "please confirm", "please review", "please approve",
    "would you", "will you", "do you", "are you",
    "thoughts?", "feedback?", "input?",
]

ACTION_KEYWORDS = [
    "please", "can you", "could you", "need to", "need you to",
    "by end of day", "by eod", "by cob", "by tomorrow",
    "deadline", "follow up", "follow-up", "review", "approve",
    "submit", "complete", "schedule", "update", "send",
    "action required", "action needed", "to-do", "todo",
]

NOREPLY_PATTERNS = [
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "notifications@",
    "alert@", "alerts@", "system@", "auto@",
]

# ANSI color codes
class Color:
    RED = "\033[91m"
    YELLOW = "\033[93m"
    GREEN = "\033[92m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    MAGENTA = "\033[95m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"
    UNDERLINE = "\033[4m"

NO_COLOR = type("NoColor", (), {k: "" for k in dir(Color) if not k.startswith("_")})()

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate(credentials_path: str, token_path: str) -> object:
    """Authenticate with Gmail API via OAuth2."""
    creds = None

    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print("  Refreshing expired token...")
            creds.refresh(Request())
        else:
            if not os.path.exists(credentials_path):
                print(f"\n[ERROR] credentials.json not found at: {credentials_path}")
                print("\nTo set up Gmail API access:")
                print("  1. Go to https://console.cloud.google.com/")
                print("  2. Create a project (or select existing)")
                print("  3. Enable the Gmail API")
                print("  4. Go to Credentials → Create Credentials → OAuth 2.0 Client ID")
                print("  5. Choose 'Desktop app' as application type")
                print("  6. Download the JSON and save it as:")
                print(f"     {credentials_path}\n")
                sys.exit(1)

            print("  Opening browser for OAuth consent...")
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())
        print("  Token saved for future use.")

    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------------------
# Email Fetching
# ---------------------------------------------------------------------------

def fetch_emails(service, hours: int, max_results: int, labels: list[str] | None):
    """Fetch emails from the last N hours."""
    query = f"newer_than:{hours}h"
    if labels:
        for label in labels:
            query += f" label:{label}"

    print(f"  Searching: {query}")
    results = service.users().messages().list(
        userId="me", q=query, maxResults=max_results
    ).execute()

    messages = results.get("messages", [])
    if not messages:
        return []

    emails = []
    total = len(messages)
    for i, msg_ref in enumerate(messages, 1):
        sys.stdout.write(f"\r  Fetching email {i}/{total}...")
        sys.stdout.flush()

        msg = service.users().messages().get(
            userId="me", id=msg_ref["id"], format="full"
        ).execute()
        emails.append(parse_email(msg))

    print()  # newline after progress
    return emails


def parse_email(msg: dict) -> dict:
    """Parse a Gmail API message into a clean dict."""
    headers = {h["name"].lower(): h["value"] for h in msg["payload"]["headers"]}

    # Extract body
    body = extract_body(msg["payload"])

    # Parse date
    date_str = headers.get("date", "")
    try:
        date = parsedate_to_datetime(date_str)
    except Exception:
        date = datetime.now(timezone.utc)

    labels = msg.get("labelIds", [])

    return {
        "id": msg["id"],
        "thread_id": msg["threadId"],
        "subject": headers.get("subject", "(no subject)"),
        "from": headers.get("from", "unknown"),
        "to": headers.get("to", ""),
        "cc": headers.get("cc", ""),
        "date": date,
        "snippet": html.unescape(msg.get("snippet", "")),
        "body": body,
        "labels": labels,
        "is_unread": "UNREAD" in labels,
        "is_starred": "STARRED" in labels,
        "is_important": "IMPORTANT" in labels,
    }


def extract_body(payload: dict) -> str:
    """Recursively extract text body from message payload."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

    if payload.get("mimeType") == "text/html" and payload.get("body", {}).get("data"):
        raw = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
        # Strip HTML tags for a rough plain-text extraction
        return re.sub(r"<[^>]+>", " ", raw).strip()

    for part in payload.get("parts", []):
        result = extract_body(part)
        if result:
            return result

    return ""


# ---------------------------------------------------------------------------
# Categorization & Analysis
# ---------------------------------------------------------------------------

def categorize_email(email: dict) -> str:
    """Assign a category to an email."""
    subj = email["subject"].lower()
    body_lower = email["body"][:2000].lower() if email["body"] else ""
    sender = email["from"].lower()
    labels = email["labels"]
    combined = f"{subj} {body_lower}"

    # Check automated / system first
    if any(p in sender for p in NOREPLY_PATTERNS):
        return "automated"
    if "CATEGORY_UPDATES" in labels:
        return "automated"

    # Check promotions
    if "CATEGORY_PROMOTIONS" in labels:
        return "promotions"
    if "unsubscribe" in body_lower:
        return "promotions"

    # Check urgent
    if any(kw in subj for kw in URGENCY_KEYWORDS):
        return "urgent"
    if email["is_important"] and any(kw in combined for kw in URGENCY_KEYWORDS):
        return "urgent"

    # Check needs response
    if any(kw in combined for kw in RESPONSE_KEYWORDS):
        return "needs_response"
    # Check if there are questions in the body
    if "?" in email["snippet"]:
        return "needs_response"

    return "informational"


def calculate_priority(email: dict, category: str) -> int:
    """Calculate a priority score (1-5, 5 = highest)."""
    score = 2  # baseline

    if email["is_important"]:
        score += 2
    if email["is_starred"]:
        score += 1

    subj = email["subject"].lower()
    if any(kw in subj for kw in URGENCY_KEYWORDS):
        score += 1

    if category == "urgent":
        score += 1
    elif category == "promotions" or category == "automated":
        score -= 1

    if email["is_unread"]:
        score += 0  # neutral, but tracked separately

    return max(1, min(5, score))


def extract_action_items(email: dict) -> list[str]:
    """Extract potential action items from email body."""
    items = []
    body = email["body"]
    if not body:
        return items

    # Split into sentences
    sentences = re.split(r"[.!?\n]+", body[:3000])

    for sentence in sentences:
        sentence = sentence.strip()
        if len(sentence) < 10 or len(sentence) > 300:
            continue

        lower = sentence.lower()
        if any(kw in lower for kw in ACTION_KEYWORDS):
            # Clean up the sentence
            clean = re.sub(r"\s+", " ", sentence).strip()
            if clean and clean not in items:
                items.append(clean)

    # Cap at 5 action items per email
    return items[:5]


def analyze_emails(emails: list[dict]) -> list[dict]:
    """Categorize, score, and extract action items for all emails."""
    for email in emails:
        email["category"] = categorize_email(email)
        email["priority"] = calculate_priority(email, email["category"])
        email["action_items"] = extract_action_items(email)

    # Sort by priority descending, then date descending
    emails.sort(key=lambda e: (-e["priority"], -e["date"].timestamp()))
    return emails


# ---------------------------------------------------------------------------
# Console Output
# ---------------------------------------------------------------------------

CATEGORY_INFO = {
    "urgent":         {"emoji": "🔴", "label": "Urgent / Action Required", "color_attr": "RED"},
    "needs_response": {"emoji": "🟡", "label": "Needs Response",          "color_attr": "YELLOW"},
    "informational":  {"emoji": "🟢", "label": "FYI / Informational",     "color_attr": "GREEN"},
    "promotions":     {"emoji": "📢", "label": "Marketing / Promotions",  "color_attr": "MAGENTA"},
    "automated":      {"emoji": "🤖", "label": "Automated / System",      "color_attr": "CYAN"},
}

PRIORITY_BARS = {
    5: "█████",
    4: "████░",
    3: "███░░",
    2: "██░░░",
    1: "█░░░░",
}


def print_console_report(emails: list[dict], hours: int, c):
    """Print a colored console report."""
    print()
    print(f"{c.BOLD}{c.UNDERLINE}📬  Gmail Review — Last {hours} Hours{c.RESET}")
    print(f"{c.DIM}Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{c.RESET}")
    print()

    if not emails:
        print(f"  {c.GREEN}No emails found in the last {hours} hours. Inbox zero! 🎉{c.RESET}")
        return

    # ---- Summary Stats ----
    total = len(emails)
    unread = sum(1 for e in emails if e["is_unread"])
    cats = {}
    for e in emails:
        cats[e["category"]] = cats.get(e["category"], 0) + 1

    print(f"{c.BOLD}  Summary{c.RESET}")
    print(f"  {'─' * 45}")
    print(f"  Total emails:   {c.BOLD}{total}{c.RESET}")
    print(f"  Unread:         {c.BOLD}{unread}{c.RESET}")
    print()

    for cat_key, info in CATEGORY_INFO.items():
        count = cats.get(cat_key, 0)
        if count > 0:
            color = getattr(c, info["color_attr"])
            print(f"  {info['emoji']}  {color}{info['label']}: {count}{c.RESET}")
    print()

    # ---- Emails by Category ----
    for cat_key, info in CATEGORY_INFO.items():
        cat_emails = [e for e in emails if e["category"] == cat_key]
        if not cat_emails:
            continue

        color = getattr(c, info["color_attr"])
        print(f"{c.BOLD}{color}{'━' * 55}{c.RESET}")
        print(f"{c.BOLD}{color}  {info['emoji']}  {info['label']} ({len(cat_emails)}){c.RESET}")
        print(f"{c.BOLD}{color}{'━' * 55}{c.RESET}")

        for email in cat_emails:
            pbar = PRIORITY_BARS.get(email["priority"], "░░░░░")
            unread_marker = f" {c.RED}● NEW{c.RESET}" if email["is_unread"] else ""
            star = " ⭐" if email["is_starred"] else ""

            sender_name = extract_sender_name(email["from"])
            time_str = email["date"].strftime("%I:%M %p")

            print(f"\n  {c.BOLD}{email['subject']}{c.RESET}{unread_marker}{star}")
            print(f"  {c.DIM}From: {sender_name}  •  {time_str}  •  Priority: {pbar}{c.RESET}")
            print(f"  {email['snippet'][:120]}")

            if email["action_items"]:
                print(f"  {c.YELLOW}📋 Action Items:{c.RESET}")
                for item in email["action_items"]:
                    print(f"     → {item[:100]}")

        print()

    # ---- All Action Items ----
    all_actions = []
    for e in emails:
        for item in e["action_items"]:
            all_actions.append((e["subject"], extract_sender_name(e["from"]), item, e["priority"]))

    if all_actions:
        print(f"{c.BOLD}{c.YELLOW}{'━' * 55}{c.RESET}")
        print(f"{c.BOLD}{c.YELLOW}  📋  All Action Items ({len(all_actions)}){c.RESET}")
        print(f"{c.BOLD}{c.YELLOW}{'━' * 55}{c.RESET}")
        for subj, sender, item, pri in all_actions:
            pri_color = c.RED if pri >= 4 else (c.YELLOW if pri >= 3 else c.GREEN)
            print(f"\n  {pri_color}[P{pri}]{c.RESET} {c.BOLD}{subj}{c.RESET}")
            print(f"  {c.DIM}From: {sender}{c.RESET}")
            print(f"     → {item[:150]}")
        print()


def extract_sender_name(from_str: str) -> str:
    """Extract readable name from 'Name <email>' format."""
    match = re.match(r'"?([^"<]+)"?\s*<', from_str)
    if match:
        return match.group(1).strip()
    return from_str.split("@")[0] if "@" in from_str else from_str


# ---------------------------------------------------------------------------
# Markdown Output
# ---------------------------------------------------------------------------

def generate_markdown_report(emails: list[dict], hours: int, output_dir: str) -> str:
    """Generate a markdown report and save to file."""
    os.makedirs(output_dir, exist_ok=True)
    filename = f"report-{datetime.now().strftime('%Y-%m-%d')}.md"
    filepath = os.path.join(output_dir, filename)

    lines = []

    lines.append(f"# 📬 Gmail Review — Last {hours} Hours")
    lines.append(f"> Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    if not emails:
        lines.append("**No emails found. Inbox zero! 🎉**")
        _write_md(filepath, lines)
        return filepath

    # ---- Executive Summary ----
    total = len(emails)
    unread = sum(1 for e in emails if e["is_unread"])
    cats = {}
    for e in emails:
        cats[e["category"]] = cats.get(e["category"], 0) + 1

    lines.append("## Executive Summary")
    lines.append("")
    lines.append(f"| Metric | Count |")
    lines.append(f"|--------|-------|")
    lines.append(f"| **Total Emails** | {total} |")
    lines.append(f"| **Unread** | {unread} |")

    for cat_key, info in CATEGORY_INFO.items():
        count = cats.get(cat_key, 0)
        lines.append(f"| {info['emoji']} {info['label']} | {count} |")
    lines.append("")

    # ---- Full Email Table ----
    lines.append("## All Emails")
    lines.append("")
    lines.append("| Priority | Category | From | Subject | Time | Status |")
    lines.append("|----------|----------|------|---------|------|--------|")

    for e in emails:
        info = CATEGORY_INFO.get(e["category"], {})
        emoji = info.get("emoji", "❓")
        sender = extract_sender_name(e["from"])
        time_str = e["date"].strftime("%I:%M %p")
        status = "🔵 Unread" if e["is_unread"] else "Read"
        star = " ⭐" if e["is_starred"] else ""
        subj = e["subject"].replace("|", "\\|")[:60]
        sender = sender.replace("|", "\\|")[:25]
        lines.append(f"| P{e['priority']} | {emoji} | {sender} | {subj}{star} | {time_str} | {status} |")
    lines.append("")

    # ---- Emails by Category ----
    for cat_key, info in CATEGORY_INFO.items():
        cat_emails = [e for e in emails if e["category"] == cat_key]
        if not cat_emails:
            continue

        lines.append(f"## {info['emoji']} {info['label']} ({len(cat_emails)})")
        lines.append("")

        for email in cat_emails:
            unread_badge = " `UNREAD`" if email["is_unread"] else ""
            star_badge = " ⭐" if email["is_starred"] else ""
            sender = extract_sender_name(email["from"])
            time_str = email["date"].strftime("%I:%M %p")

            lines.append(f"### {email['subject']}{unread_badge}{star_badge}")
            lines.append(f"**From:** {sender} &nbsp;|&nbsp; **Time:** {time_str} &nbsp;|&nbsp; **Priority:** P{email['priority']}")
            lines.append("")
            lines.append(f"> {email['snippet'][:200]}")
            lines.append("")

            if email["action_items"]:
                lines.append("**Action Items:**")
                for item in email["action_items"]:
                    lines.append(f"- [ ] {item[:150]}")
                lines.append("")

        lines.append("---")
        lines.append("")

    # ---- Action Items Summary ----
    all_actions = []
    for e in emails:
        for item in e["action_items"]:
            all_actions.append((e["subject"], extract_sender_name(e["from"]), item, e["priority"]))

    if all_actions:
        lines.append("## 📋 Action Items Summary")
        lines.append("")
        lines.append("| Priority | From | Subject | Action |")
        lines.append("|----------|------|---------|--------|")
        for subj, sender, item, pri in all_actions:
            subj_clean = subj.replace("|", "\\|")[:40]
            sender_clean = sender.replace("|", "\\|")[:20]
            item_clean = item.replace("|", "\\|")[:80]
            lines.append(f"| P{pri} | {sender_clean} | {subj_clean} | {item_clean} |")
        lines.append("")

    _write_md(filepath, lines)
    return filepath


def _write_md(filepath: str, lines: list[str]):
    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="📬 Gmail Review — Categorize, prioritize, and extract action items from recent emails",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python review_gmail.py                        # Review last 24 hours
  python review_gmail.py --hours 8              # Review last 8 hours (workday)
  python review_gmail.py --max-results 100      # Fetch up to 100 emails
  python review_gmail.py --labels INBOX          # Only INBOX emails
  python review_gmail.py --no-color              # Plain console output
  python review_gmail.py --output-dir ./reports  # Custom report location

Setup:
  1. Enable Gmail API at https://console.cloud.google.com/
  2. Create OAuth 2.0 Client ID (Desktop app)
  3. Download credentials.json to the execution/ directory
        """,
    )
    parser.add_argument("--hours", type=int, default=24, help="Hours to look back (default: 24)")
    parser.add_argument("--max-results", type=int, default=50, help="Max emails to fetch (default: 50)")
    parser.add_argument("--output-dir", type=str, default=".tmp/gmail-review", help="Output dir for markdown report")
    parser.add_argument("--no-color", action="store_true", help="Disable colored console output")
    parser.add_argument("--credentials", type=str, default=None, help="Path to credentials.json")
    parser.add_argument("--labels", type=str, default=None, help="Comma-separated Gmail labels to filter")
    parser.add_argument("--use-ai", action="store_true", help="Use AI-powered smart triage instead of keyword analysis")

    args = parser.parse_args()

    # Resolve paths
    script_dir = Path(__file__).parent.resolve()
    creds_path = args.credentials or str(script_dir / "credentials.json")
    token_path = str(script_dir / "token.json")

    c = NO_COLOR if args.no_color else Color

    label_list = [l.strip() for l in args.labels.split(",")] if args.labels else None

    print(f"\n{c.BOLD}📬  Gmail Review{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    # Step 1: Authenticate
    print(f"\n{c.CYAN}[1/4] Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}✓ Authenticated{c.RESET}")

    # AI-powered smart triage mode
    if args.use_ai:
        from execution.smart_triage import run_smart_triage
        from execution.gmail_utils import load_env_key
        api_key = load_env_key("GEMINI_API_KEY")
        run_smart_triage(service, args.hours, api_key, output_dir=args.output_dir, c=c)
        print(f"\n{c.BOLD}Done!{c.RESET}\n")
        return

    # Step 2: Fetch emails
    print(f"\n{c.CYAN}[2/4] Fetching emails (last {args.hours}h)...{c.RESET}")
    emails = fetch_emails(service, args.hours, args.max_results, label_list)
    print(f"  {c.GREEN}✓ Found {len(emails)} email(s){c.RESET}")

    # Step 3: Analyze
    print(f"\n{c.CYAN}[3/4] Analyzing & categorizing...{c.RESET}")
    emails = analyze_emails(emails)
    print(f"  {c.GREEN}✓ Analysis complete{c.RESET}")

    # Step 4: Output
    print(f"\n{c.CYAN}[4/4] Generating reports...{c.RESET}")
    report_path = generate_markdown_report(emails, args.hours, args.output_dir)
    print(f"  {c.GREEN}✓ Markdown report saved: {report_path}{c.RESET}")

    # Print console report
    print_console_report(emails, args.hours, c)

    print(f"{c.BOLD}Done! {c.RESET}Report saved to: {c.UNDERLINE}{report_path}{c.RESET}\n")


if __name__ == "__main__":
    main()
