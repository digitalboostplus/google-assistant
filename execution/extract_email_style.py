#!/usr/bin/env python3
"""
Email Style Extractor
---------------------
Scan sent emails and build a JSON writing-style database.

The output JSON contains:
  - style_profile: greetings, sign-offs, avg length, tone
  - examples: categorized sent email samples

Requirements:
    pip install google-auth-oauthlib google-api-python-client

Usage:
    python extract_email_style.py --since 2025-08-01
    python extract_email_style.py --since 2025-08-01 --max-examples 10
"""

import argparse
import base64
import html
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
except ImportError:
    print("\n[ERROR] Missing dependencies. Install with:")
    print("  pip install google-auth-oauthlib google-api-python-client\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
]

# Email categories with detection keywords
CATEGORIES = {
    "follow_up": {
        "subject_patterns": [r"^re:", r"follow up", r"checking in", r"circling back",
                             r"just wanted to", r"touching base"],
        "body_patterns": [r"following up", r"wanted to check", r"any update",
                          r"circle back", r"just checking"],
    },
    "introduction": {
        "subject_patterns": [r"intro", r"nice to meet", r"connecting"],
        "body_patterns": [r"my name is", r"i'd like to introduce", r"pleasure to meet",
                          r"reaching out", r"wanted to connect"],
    },
    "scheduling": {
        "subject_patterns": [r"meeting", r"schedule", r"calendar", r"availability",
                             r"call", r"sync"],
        "body_patterns": [r"available", r"schedule", r"calendar", r"what time",
                          r"let's set up", r"work for you", r"minutes"],
    },
    "client_response": {
        "subject_patterns": [r"^re:", r"proposal", r"project", r"deliverable",
                             r"update", r"report"],
        "body_patterns": [r"attached", r"please find", r"as discussed",
                          r"happy to help", r"let me know if", r"moving forward"],
    },
    "thank_you": {
        "subject_patterns": [r"thank", r"appreciate"],
        "body_patterns": [r"thank you", r"thanks for", r"appreciate",
                          r"grateful", r"means a lot"],
    },
    "request": {
        "subject_patterns": [r"request", r"help", r"question", r"need"],
        "body_patterns": [r"could you", r"would you mind", r"can you",
                          r"i need", r"would appreciate", r"looking for"],
    },
    "casual": {
        "subject_patterns": [],
        "body_patterns": [r"haha", r"lol", r"awesome", r"cool", r"sounds good",
                          r"no worries", r"for sure"],
    },
}

# Common greetings and sign-offs to detect
GREETINGS = [
    "hey", "hi", "hello", "good morning", "good afternoon", "good evening",
    "hi there", "hey there", "howdy", "dear", "greetings",
]

SIGNOFFS = [
    "best", "thanks", "thank you", "cheers", "regards", "best regards",
    "kind regards", "warm regards", "sincerely", "talk soon", "take care",
    "all the best", "respectfully", "sent from",
]


class Color:
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"

NO_COLOR = type("NoColor", (), {k: "" for k in dir(Color) if not k.startswith("_")})()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def authenticate(credentials_path: str, token_path: str):
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None
        if not creds:
            if not os.path.exists(credentials_path):
                print(f"\n[ERROR] credentials.json not found at: {credentials_path}")
                sys.exit(1)
            print("  Opening browser for OAuth consent...")
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())
        print("  Token saved.")

    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------------------
# Email Fetching (batch)
# ---------------------------------------------------------------------------

def fetch_sent_emails(service, since_date: str, c=Color):
    """Fetch sent emails since a date using batch API."""
    query = f"in:sent after:{since_date}"
    print(f"\n{c.CYAN}[Fetch] Scanning sent emails since {since_date}...{c.RESET}")

    # Step 1: Collect message IDs
    all_ids = []
    page_token = None
    page = 0

    while True:
        page += 1
        sys.stdout.write(f"\r  Listing page {page}...")
        sys.stdout.flush()

        kwargs = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token

        results = service.users().messages().list(**kwargs).execute()
        messages = results.get("messages", [])
        all_ids.extend(m["id"] for m in messages)

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"\r  Found {len(all_ids)} sent emails across {page} page(s)")

    if not all_ids:
        return []

    # Step 2: Batch fetch with full body
    emails = []
    total = len(all_ids)
    BATCH_SIZE = 50  # smaller batch for full body fetch

    def _make_callback(email_list):
        def _callback(request_id, response, exception):
            if exception:
                return

            headers = {}
            for h in response.get("payload", {}).get("headers", []):
                headers[h["name"].lower()] = h["value"]

            date_str = headers.get("date", "")
            try:
                date = parsedate_to_datetime(date_str)
            except Exception:
                date = datetime.now(timezone.utc)

            # Extract body text
            body = _extract_body(response.get("payload", {}))

            email_list.append({
                "id": response["id"],
                "subject": headers.get("subject", "(no subject)"),
                "to": headers.get("to", ""),
                "from": headers.get("from", ""),
                "date": date.isoformat(),
                "body": body,
                "snippet": html.unescape(response.get("snippet", "")),
            })
        return _callback

    for start in range(0, total, BATCH_SIZE):
        batch_end = min(start + BATCH_SIZE, total)
        sys.stdout.write(f"\r  Fetching details {batch_end}/{total}...")
        sys.stdout.flush()

        batch = service.new_batch_http_request()
        for msg_id in all_ids[start:batch_end]:
            batch.add(
                service.users().messages().get(
                    userId="me", id=msg_id, format="full",
                ),
                callback=_make_callback(emails),
            )
        batch.execute()
        time.sleep(0.3)

    print()
    return emails


def _extract_body(payload: dict) -> str:
    """Recursively extract plain text body from email payload."""
    body_text = ""

    mime_type = payload.get("mimeType", "")

    # Direct body
    if mime_type == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            try:
                body_text = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                pass
        return body_text

    # Multipart — recurse
    parts = payload.get("parts", [])
    for part in parts:
        part_mime = part.get("mimeType", "")
        if part_mime == "text/plain":
            data = part.get("body", {}).get("data", "")
            if data:
                try:
                    body_text = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                except Exception:
                    pass
            return body_text  # prefer plain text
        elif part_mime.startswith("multipart/"):
            result = _extract_body(part)
            if result:
                return result

    # Fallback: try HTML
    for part in parts:
        if part.get("mimeType") == "text/html":
            data = part.get("body", {}).get("data", "")
            if data:
                try:
                    raw_html = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                    body_text = re.sub(r"<[^>]+>", " ", raw_html)
                    body_text = re.sub(r"\s+", " ", body_text).strip()
                except Exception:
                    pass
            return body_text

    return body_text


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def categorize_email(subject: str, body: str) -> str:
    """Categorize an email based on subject and body patterns."""
    subject_lower = subject.lower()
    body_lower = body.lower()[:500]  # first 500 chars

    scores = {}
    for cat, patterns in CATEGORIES.items():
        score = 0
        for pat in patterns["subject_patterns"]:
            if re.search(pat, subject_lower):
                score += 2
        for pat in patterns["body_patterns"]:
            if re.search(pat, body_lower):
                score += 1
        scores[cat] = score

    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "general"


def extract_greeting(body: str) -> str | None:
    """Extract the greeting from an email body."""
    first_lines = body.strip().split("\n")[:3]
    first_text = " ".join(first_lines).lower().strip()

    for greeting in sorted(GREETINGS, key=len, reverse=True):
        if first_text.startswith(greeting):
            # Extract the full greeting line
            for line in first_lines:
                if line.strip().lower().startswith(greeting):
                    return line.strip().rstrip(",!.")
            return greeting.title()
    return None


def extract_signoff(body: str) -> str | None:
    """Extract the sign-off from an email body."""
    lines = body.strip().split("\n")
    # Check last 5 non-empty lines
    last_lines = [l.strip() for l in lines[-8:] if l.strip()]

    for line in last_lines:
        line_lower = line.lower().rstrip(",!.")
        for signoff in sorted(SIGNOFFS, key=len, reverse=True):
            if line_lower.startswith(signoff):
                return line.rstrip(",!.").strip()
    return None


def _clean_body_for_storage(body: str) -> str:
    """Clean email body for JSON storage — remove quoted replies, signatures."""
    lines = body.split("\n")
    clean_lines = []

    for line in lines:
        # Stop at quoted reply markers
        stripped = line.strip()
        if stripped.startswith(">"):
            break
        if re.match(r"^On .+ wrote:$", stripped):
            break
        if stripped.startswith("---------- Forwarded message"):
            break
        if stripped == "--":
            break
        clean_lines.append(line)

    # Remove trailing empty lines
    while clean_lines and not clean_lines[-1].strip():
        clean_lines.pop()

    return "\n".join(clean_lines).strip()


def build_style_db(emails: list[dict], max_per_category: int, c=Color) -> dict:
    """Analyze emails and build the style database."""
    print(f"\n{c.CYAN}[Analyze] Processing {len(emails)} sent emails...{c.RESET}")

    greeting_counts = Counter()
    signoff_counts = Counter()
    category_counts = Counter()
    word_counts = []
    examples_by_cat = defaultdict(list)

    for e in emails:
        body = e.get("body", "")
        if not body or len(body.strip()) < 20:
            continue

        clean_body = _clean_body_for_storage(body)
        if len(clean_body.strip()) < 20:
            continue

        # Categorize
        category = categorize_email(e["subject"], clean_body)
        category_counts[category] += 1

        # Extract patterns
        greeting = extract_greeting(clean_body)
        if greeting:
            greeting_counts[greeting] += 1

        signoff = extract_signoff(clean_body)
        if signoff:
            signoff_counts[signoff] += 1

        # Word count
        words = len(clean_body.split())
        word_counts.append(words)

        # Collect example
        if len(examples_by_cat[category]) < max_per_category:
            to_domain = ""
            to_addr = e.get("to", "")
            domain_match = re.search(r"@([\w.-]+)", to_addr)
            if domain_match:
                to_domain = domain_match.group(1).lower()

            examples_by_cat[category].append({
                "category": category,
                "subject": e["subject"],
                "to_domain": to_domain,
                "date": e["date"],
                "body": clean_body[:2000],  # cap at 2000 chars
                "word_count": words,
            })

    # Build style profile
    avg_words = int(sum(word_counts) / len(word_counts)) if word_counts else 0

    # Determine tone
    casual_signals = sum(1 for e in emails if any(
        w in e.get("body", "").lower()[:200]
        for w in ["hey", "haha", "lol", "awesome", "cool", "!"]
    ))
    formal_signals = sum(1 for e in emails if any(
        w in e.get("body", "").lower()[:200]
        for w in ["dear", "sincerely", "respectfully", "please find", "pursuant"]
    ))

    total = len(emails) or 1
    if casual_signals / total > 0.5:
        tone = "casual"
    elif formal_signals / total > 0.3:
        tone = "formal"
    else:
        tone = "professional-casual"

    # Flatten examples
    all_examples = []
    for cat_examples in examples_by_cat.values():
        all_examples.extend(cat_examples)

    style_db = {
        "style_profile": {
            "common_greetings": [g for g, _ in greeting_counts.most_common(5)],
            "common_signoffs": [s for s, _ in signoff_counts.most_common(5)],
            "avg_length_words": avg_words,
            "tone": tone,
            "total_emails_analyzed": len(emails),
            "generated_at": datetime.now().isoformat(),
        },
        "categories": dict(category_counts.most_common()),
        "examples": all_examples,
    }

    # Print summary
    print(f"\n{c.BOLD}  📊 Style Profile{c.RESET}")
    print(f"  {'─' * 45}")
    print(f"  Emails analyzed:   {c.BOLD}{len(emails)}{c.RESET}")
    print(f"  Avg word count:    {avg_words}")
    print(f"  Tone:              {tone}")
    print(f"  Examples saved:    {len(all_examples)}")

    print(f"\n  {c.BOLD}Greetings:{c.RESET}")
    for g, count in greeting_counts.most_common(5):
        print(f"    {g:25s} ({count}x)")

    print(f"\n  {c.BOLD}Sign-offs:{c.RESET}")
    for s, count in signoff_counts.most_common(5):
        print(f"    {s:25s} ({count}x)")

    print(f"\n  {c.BOLD}Categories:{c.RESET}")
    for cat, count in category_counts.most_common():
        ex_count = len(examples_by_cat[cat])
        print(f"    {cat:20s} {count:4d} emails  ({ex_count} examples saved)")

    return style_db


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="📝 Email Style Extractor — Build a writing-style database from sent emails",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--since", type=str, default=None,
                        help="Start date YYYY-MM-DD (default: 6 months ago)")
    parser.add_argument("--max-examples", type=int, default=5,
                        help="Max examples per category (default: 5)")
    parser.add_argument("--output", type=str, default=None,
                        help="Output JSON path")
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    # Defaults
    if not args.since:
        six_months_ago = datetime.now(timezone.utc) - timedelta(days=180)
        args.since = six_months_ago.strftime("%Y/%m/%d")
    else:
        args.since = args.since.replace("-", "/")

    script_dir = Path(__file__).parent.resolve()
    creds_path = args.credentials or str(script_dir / "credentials.json")
    token_path = str(script_dir / "token_readonly.json")

    if not args.output:
        args.output = str(script_dir.parent / ".agent" / "skills" /
                          "email-organizer" / "data" / "email_style_db.json")

    print(f"\n{c.BOLD}📝  Email Style Extractor{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    # Auth
    print(f"\n{c.CYAN}Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}✓ Authenticated{c.RESET}")

    # Fetch
    emails = fetch_sent_emails(service, args.since, c)
    if not emails:
        print(f"  {c.YELLOW}No sent emails found!{c.RESET}")
        return

    # Analyze & build DB
    style_db = build_style_db(emails, args.max_examples, c)

    # Save
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(style_db, f, indent=2, ensure_ascii=False)

    print(f"\n  {c.GREEN}✓ Style database saved: {args.output}{c.RESET}")
    print(f"  {c.DIM}  {len(style_db['examples'])} examples across "
          f"{len(style_db['categories'])} categories{c.RESET}")
    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
