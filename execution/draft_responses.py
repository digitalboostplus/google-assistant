#!/usr/bin/env python3
"""
Email Auto-Drafter
------------------
Scan inbox for emails needing responses and draft AI replies using Gemini.

Uses the style database (email_style_db.json) to match your writing voice.
Drafts are saved to Gmail for review before sending.

Requirements:
    pip install google-auth-oauthlib google-api-python-client google-generativeai

Usage:
    python draft_responses.py --hours 24 --dry-run
    python draft_responses.py --hours 24
    python draft_responses.py --hours 24 --model gemini-2.0-flash
"""

import argparse
import base64
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from execution.logger import log_action, track_interest
    from execution.analysis_engine import analyze_email
except ImportError:
    print("\n[ERROR] Missing dependencies. Install with:")
    print("  pip install google-auth-oauthlib google-api-python-client google-generativeai\n")
    sys.exit(1)

try:
    import google.generativeai as genai
except ImportError:
    print("\n[ERROR] Missing google-generativeai. Install with:")
    print("  pip install google-generativeai\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
]

# Senders to skip (automated/no-reply)
SKIP_SENDERS = {
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "notifications", "notification", "mailer-daemon",
    "postmaster", "support", "info", "billing", "invoice",
    "newsletter", "marketing", "updates", "alert", "alerts",
}

# Domains to skip (automated services)
SKIP_DOMAINS = {
    "github.com", "gitlab.com", "bitbucket.org",
    "google.com", "accounts.google.com",
    "stripe.com", "paypal.com",
    "slack.com", "discord.com",
    "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "amazon.com", "aws.amazon.com",
    "vercel.com", "netlify.com", "cloudflare.com",
    "notion.so", "trello.com", "asana.com",
    "zoom.us", "calendly.com",
    "sentry.io", "datadog.com",
}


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

def authenticate(credentials_path: str, token_path: str, scopes: list = None):
    """Authenticate with Gmail API."""
    if scopes is None:
        scopes = SCOPES
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, scopes)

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
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------------------
# Email Fetching
# ---------------------------------------------------------------------------

def _extract_body(payload: dict) -> str:
    """Recursively extract plain text body from email payload."""
    mime_type = payload.get("mimeType", "")

    if mime_type == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            try:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                pass
        return ""

    parts = payload.get("parts", [])
    for part in parts:
        if part.get("mimeType") == "text/plain":
            data = part.get("body", {}).get("data", "")
            if data:
                try:
                    return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                except Exception:
                    pass
            return ""
        elif part.get("mimeType", "").startswith("multipart/"):
            result = _extract_body(part)
            if result:
                return result

    for part in parts:
        if part.get("mimeType") == "text/html":
            data = part.get("body", {}).get("data", "")
            if data:
                try:
                    raw_html = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                    text = re.sub(r"<[^>]+>", " ", raw_html)
                    return re.sub(r"\s+", " ", text).strip()
                except Exception:
                    pass

    return ""


def fetch_inbox_emails(service, hours: int = None, c=Color, query: str = None):
    """Fetch inbox emails matching a query or from the last N hours."""
    if query is None:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        cutoff_str = cutoff.strftime("%Y/%m/%d")
        query = f"in:inbox after:{cutoff_str} -in:sent -in:draft"

    print(f"\n{c.CYAN}[Fetch] Scanning inbox (Query: {query})...{c.RESET}")

    # Collect IDs
    all_ids = []
    page_token = None
    page = 0

    while True:
        page += 1
        kwargs = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token
        results = service.users().messages().list(**kwargs).execute()
        messages = results.get("messages", [])
        all_ids.extend(m["id"] for m in messages)
        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"  Found {len(all_ids)} inbox emails")

    if not all_ids:
        return []

    # Batch fetch
    emails = []
    BATCH_SIZE = 50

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

            body = _extract_body(response.get("payload", {}))
            labels = response.get("labelIds", [])

            email_list.append({
                "id": response["id"],
                "thread_id": response["threadId"],
                "subject": headers.get("subject", "(no subject)"),
                "from": headers.get("from", ""),
                "to": headers.get("to", ""),
                "date": date,
                "body": body,
                "snippet": html.unescape(response.get("snippet", "")),
                "labels": labels,
                "message_id": headers.get("message-id", ""),
                "references": headers.get("references", ""),
            })
        return _callback

    total = len(all_ids)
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
        time.sleep(0.2)

    print()
    return emails


# ---------------------------------------------------------------------------
# Filtering — which emails need a response?
# ---------------------------------------------------------------------------

def _parse_email_address(from_header: str) -> tuple[str, str]:
    """Extract (name, email) from a From header."""
    match = re.search(r"<(.+?)>", from_header)
    if match:
        email = match.group(1).lower()
        name = from_header[:match.start()].strip().strip('"')
    else:
        email = from_header.strip().lower()
        name = ""
    return name, email


def needs_response(email: dict, analysis: dict = None, contact_data: dict = None) -> bool:
    """Determine if an email likely needs a human response."""
    name, addr = _parse_email_address(email["from"])
    local_part = addr.split("@")[0] if "@" in addr else ""
    domain = addr.split("@")[1] if "@" in addr else ""

    # VIP senders always need a response
    if contact_data:
        contact = contact_data.get("contacts", {}).get(addr.lower(), {})
        if contact.get("is_vip"):
            return True

    # If analysis indicates requires_your_input, return True
    if analysis and analysis.get("requires_your_input"):
        return True

    # Skip automated senders
    if local_part in SKIP_SENDERS:
        return False

    # Skip automated domains
    if domain in SKIP_DOMAINS:
        return False

    # Skip if it has List-Unsubscribe (likely newsletter)
    labels = email.get("labels", [])
    if "CATEGORY_PROMOTIONS" in labels or "CATEGORY_UPDATES" in labels:
        return False
    if "CATEGORY_SOCIAL" in labels:
        return False

    # Skip very short auto-replies
    body = email.get("body", "").strip()
    body_lower = body.lower()
    if len(body) < 15:
        return False

    # Skip auto-replies
    subject_lower = email["subject"].lower()
    auto_patterns = ["auto-reply", "automatic reply", "out of office",
                     "delivery status", "undeliverable", "returned mail",
                     "payment received", "payment confirmation",
                     "order confirmation", "receipt from"]
    if any(p in subject_lower for p in auto_patterns):
        return False
    if any(p in body_lower[:200] for p in auto_patterns):
        return False

    return True


def should_draft_proactively(email: dict, analysis: dict = None, contact_data: dict = None) -> bool:
    """Check if we should draft even without explicit needs_response criteria."""
    if not analysis:
        return False
    # VIP with requires_your_input
    _, sender = _parse_email_address(email.get("from", ""))
    contact = (contact_data or {}).get("contacts", {}).get(sender.lower(), {})
    if contact.get("is_vip") and analysis.get("requires_your_input"):
        return True
    # Deadline detected
    deadline = analysis.get("deadline_details", {})
    if deadline.get("has_deadline") and deadline.get("confidence", 0) > 0.7:
        return True
    # High priority from triage
    if analysis.get("priority") == "high" and analysis.get("is_urgent"):
        return True
    return False


# ---------------------------------------------------------------------------
# Style DB & Gemini
# ---------------------------------------------------------------------------

def load_style_db(path: str) -> dict:
    """Load the email style database."""
    if not os.path.exists(path):
        print(f"\n[ERROR] Style database not found: {path}")
        print("  Run extract_email_style.py first to build it.")
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def find_similar_examples(email: dict, style_db: dict, max_examples: int = 3,
                          analysis: dict = None, target_length: int = None) -> list[dict]:
    """Find the most relevant examples from the style DB for this email.

    Considers:
      1. AI category alignment (from analysis if available)
      2. Thread depth — shorter replies for long threads (Re: Re:)
      3. Length similarity — prefer examples close to target length
      4. Domain match — same sender domain gets a boost
      5. Subject keyword overlap
    """
    examples = style_db.get("examples", [])
    if not examples:
        return []

    subject_lower = email["subject"].lower()
    body_lower = email.get("body", "").lower()[:300]

    # Determine thread depth from subject
    re_count = len(re.findall(r'\bre:\s*', subject_lower, re.IGNORECASE))
    is_deep_thread = re_count >= 2

    # Determine target length
    if target_length is None:
        profile = style_db.get("style_profile", {})
        target_length = profile.get("avg_length_words", 80)
        # Shorter replies for deep threads
        if is_deep_thread:
            target_length = max(30, target_length // 2)

    # Get AI category from analysis if available
    ai_category = (analysis or {}).get("category", "")

    # Extract sender domain
    _, sender_addr = _parse_email_address(email["from"])
    sender_domain = sender_addr.split("@")[1] if "@" in sender_addr else ""

    # Score each example by relevance
    scored = []
    for ex in examples:
        score = 0.0
        ex_cat = ex.get("category", "")

        # 1. AI category alignment (weight: 4)
        if ai_category and ex_cat:
            # Direct category match from AI analysis
            category_map = {
                "scheduling": ["scheduling", "meeting"],
                "follow_up": ["follow_up", "client_response"],
                "client_response": ["client_response", "follow_up"],
                "request": ["request", "client_response"],
                "thank_you": ["thank_you", "acknowledgment"],
                "introduction": ["introduction", "networking"],
                "question": ["request", "client_response"],
                "update": ["follow_up", "informational"],
            }
            related_cats = category_map.get(ai_category, [ai_category])
            if ex_cat == ai_category:
                score += 4
            elif ex_cat in related_cats:
                score += 2

        # Fallback: keyword-based category matching
        if "re:" in subject_lower:
            if ex_cat in ("follow_up", "client_response"):
                score += 2
        if any(w in body_lower for w in ["schedule", "meeting", "call", "available"]):
            if ex_cat == "scheduling":
                score += 2
        if any(w in body_lower for w in ["thank", "appreciate"]):
            if ex_cat == "thank_you":
                score += 2
        if any(w in body_lower for w in ["help", "question", "need", "issue"]):
            if ex_cat in ("client_response", "request"):
                score += 2

        # 2. Thread depth — prefer shorter examples for deep threads (weight: 3)
        ex_length = len(ex.get("body", "").split())
        if is_deep_thread and ex_length < 60:
            score += 3
        elif not is_deep_thread and ex_length >= 60:
            score += 1

        # 3. Length similarity — prefer examples close to target length (weight: 3)
        if ex_length > 0 and target_length > 0:
            length_ratio = min(ex_length, target_length) / max(ex_length, target_length)
            score += length_ratio * 3  # 0 to 3 points based on closeness

        # 4. Domain match (weight: 5)
        if sender_domain and sender_domain == ex.get("to_domain", ""):
            score += 5

        # 5. Subject word overlap (weight: 1 per word)
        ex_subject_words = set(ex.get("subject", "").lower().split())
        email_subject_words = set(subject_lower.split())
        overlap = len(ex_subject_words & email_subject_words)
        score += overlap

        scored.append((score, ex))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [ex for _, ex in scored[:max_examples]]


def generate_response(email: dict, analysis: dict, style_db: dict, model_name: str,
                      api_key: str, thread_context: str = "") -> str | None:
    """Use Gemini to generate a response draft based on analysis."""
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    profile = style_db.get("style_profile", {})
    examples = find_similar_examples(email, style_db)

    # Build examples text
    examples_text = ""
    for i, ex in enumerate(examples, 1):
        examples_text += f"\n--- Example {i} ({ex.get('category', 'general')}) ---\n"
        examples_text += f"Subject: {ex.get('subject', '')}\n"
        examples_text += f"Body:\n{ex.get('body', '')[:800]}\n"

    # Clean body for prompt
    email_body = email.get("body", "")[:2000]

    # Build thread context section if provided
    thread_section = ""
    if thread_context:
        thread_section = f"""
THREAD HISTORY (previous messages in this conversation):
{thread_context}
"""

    avg_length = profile.get('avg_length_words', 80)

    prompt = f"""You are drafting an email response on behalf of a person. Match their writing style exactly.

STYLE PROFILE:
- Tone: {profile.get('tone', 'professional-casual')}
- Common greetings: {', '.join(profile.get('common_greetings', ['Hey'])[:3])}
- Common sign-offs: {', '.join(profile.get('common_signoffs', ['Thanks'])[:3])}
- Average email length: ~{avg_length} words
- Name: Brian Acquisto

EXAMPLES OF THEIR WRITING STYLE:
{examples_text}

EMAIL TO RESPOND TO:
From: {email['from']}
Subject: {email['subject']}
Date: {email['date'].strftime('%Y-%m-%d %H:%M') if hasattr(email['date'], 'strftime') else email['date']}
Body:
{email_body}
{thread_section}
ANALYSIS CONTEXT:
- Category: {analysis.get('category')}
- Priority: {analysis.get('priority')}
- Action Items: {', '.join(analysis.get('action_items', []))}
- Questions asked: {', '.join(analysis.get('questions_asked', []))}
- Meeting Details: {analysis.get('meeting_details')}

INSTRUCTIONS:
1. Write ONLY the email body — no subject line, no metadata
2. Match the tone and style from the examples above
3. Keep it concise (roughly {avg_length} words)
4. Use natural greetings and sign-offs matching the style profile
5. Be helpful and actionable
6. If you're unsure what to say, write a brief acknowledgment
7. Do NOT add any explanation or commentary — just the email body
8. Sign off as Brian Acquisto or just Brian depending on the relationship
9. Provide 3 response options separated by "---OPTION---":
   Option 1: CONCISE (~40 words, brief acknowledgment)
   Option 2: STANDARD (~{avg_length} words, full response)
   Option 3: DETAILED (~{int(avg_length * 1.5)} words, thorough response)
10. Start each option with a label like "[CONCISE]", "[STANDARD]", or "[DETAILED]" """

    try:
        response = model.generate_content(prompt)
        return response.text.strip()
    except Exception as e:
        print(f"      [ERROR] Gemini API: {e}")
        return None


# ---------------------------------------------------------------------------
# Draft Creation
# ---------------------------------------------------------------------------

def create_draft(service, email: dict, response_body: str, c=Color) -> bool:
    """Create a Gmail draft replying to the email."""
    try:
        _, sender_addr = _parse_email_address(email["from"])

        # Build reply subject
        subject = email["subject"]
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        message = MIMEText(response_body)
        message["to"] = sender_addr
        message["subject"] = subject
        if email.get("message_id"):
            message["In-Reply-To"] = email["message_id"]
            message["References"] = email.get("references", "") + " " + email["message_id"]

        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

        service.users().drafts().create(
            userId="me",
            body={
                "message": {
                    "raw": raw,
                    "threadId": email.get("thread_id", ""),
                }
            }
        ).execute()
        return True
    except Exception as e:
        print(f"      {c.RED}✗ Draft failed: {e}{c.RESET}")
        return False


def mark_as_read(service, message_id: str, c=Color) -> bool:
    """Remove UNREAD label from a message."""
    try:
        service.users().messages().batchModify(
            userId="me",
            body={
                "ids": [message_id],
                "removeLabelIds": ["UNREAD"]
            }
        ).execute()
        return True
    except Exception as e:
        print(f"      {c.RED}✗ Failed to mark as read: {e}{c.RESET}")
        return False


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_drafter(service, style_db: dict, hours: int = None, model_name: str = "gemini-2.0-flash",
                api_key: str = None, dry_run: bool = False, output_dir: str = ".tmp/gmail-drafts", c=Color, query: str = None, nfs_path: str = None):
    """Main pipeline: fetch → filter → generate → draft."""

    # Fetch inbox
    emails = fetch_inbox_emails(service, hours, c, query=query)
    if not emails:
        print(f"  {c.YELLOW}No inbox emails found.{c.RESET}")
        return

    # Filter to emails needing response
    actionable = [e for e in emails if needs_response(e)]
    skipped = len(emails) - len(actionable)

    print(f"\n{c.CYAN}[Filter]{c.RESET} {len(actionable)} need response, "
          f"{skipped} skipped (automated/promo)")

    if not actionable:
        print(f"  {c.GREEN}✓ No emails need responses!{c.RESET}")
        return

    # Show what needs response
    print(f"\n  {'─' * 60}")
    print(f"  {'From':<30s} {'Subject':<30s}")
    print(f"  {'─' * 60}")
    for e in actionable:
        name, _ = _parse_email_address(e["from"])
        name = name[:28] or _[: 28]
        subj = e["subject"][:28]
        print(f"  {name:<30s} {subj:<30s}")

    if dry_run:
        print(f"\n  {c.YELLOW}[DRY RUN] Would draft {len(actionable)} responses{c.RESET}")

        # Generate report
        os.makedirs(output_dir, exist_ok=True)
        report_path = os.path.join(output_dir,
                                   f"draft-report-{datetime.now().strftime('%Y-%m-%d')}.md")
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(f"# Email Draft Report — {datetime.now().strftime('%Y-%m-%d')}\n\n")
            f.write(f"**Mode**: Dry run\n")
            f.write(f"**Emails scanned**: {len(emails)}\n")
            f.write(f"**Need response**: {len(actionable)}\n\n")
            for i, e in enumerate(actionable, 1):
                name, addr = _parse_email_address(e["from"])
                f.write(f"## {i}. {name or addr}\n")
                f.write(f"- **Subject**: {e['subject']}\n")
                f.write(f"- **From**: {e['from']}\n")
                f.write(f"- **Date**: {e['date']}\n")
                f.write(f"- **Snippet**: {e.get('snippet', '')[:150]}\n\n")

        print(f"  ✓ Report saved: {report_path}")
        return

    # Generate and draft responses
    print(f"\n{c.CYAN}[Draft] Generating AI responses with {model_name}...{c.RESET}")
    drafted = 0
    failed = 0

    for e in actionable:
        name, addr = _parse_email_address(e["from"])
        display = (name or addr)[:35]
        sys.stdout.write(f"  {display:<35s} ... ")
        sys.stdout.flush()

        # Analyze email first
        analysis = analyze_email(e["body"], e["subject"], e["from"], api_key, model_name)
        
        # Generate response
        response_body = generate_response(e, analysis, style_db, model_name, api_key)
        if not response_body:
            print(f"{c.RED}✗ Generation failed{c.RESET}")
            failed += 1
            continue

        # Create draft
        if create_draft(service, e, response_body, c):
            print(f"{c.GREEN}✓ Draft created{c.RESET}")
            
            # Log action
            if nfs_path:
                details = f"Created AI draft for {e['from']}"
                notes = f"Subject: {e['subject']}\n"
                notes += f"Analysis: {analysis.get('category')} ({analysis.get('priority')})\n"
                if analysis.get('action_items'):
                    notes += f"Actions: {len(analysis['action_items'])} found\n"
                notes += f"Response: {response_body[:200]}..."
                
                log_action(nfs_path, "Draft Created", details, notes)
                
                # Track Interest (High score for drafted emails)
                _, addr = _parse_email_address(e.get("from", ""))
                if "@" in addr:
                    domain = addr.split("@")[-1]
                    track_interest(nfs_path, domain, "AI Draft created (Interaction)", score=2)

            # Mark as read so it's not picked up again
            if mark_as_read(service, e["id"], c):
                print(f"      {c.DIM}✓ Marked as read{c.RESET}")
            drafted += 1
        else:
            failed += 1

        time.sleep(1)  # rate limit Gemini

    print(f"\n  {c.GREEN}✓ Drafts created: {drafted}{c.RESET}  "
          f"{c.RED}✗ Failed: {failed}{c.RESET}")
    print(f"  → Open Gmail Drafts to review and send responses")

    # Save report
    os.makedirs(output_dir, exist_ok=True)
    report_path = os.path.join(output_dir,
                               f"draft-report-{datetime.now().strftime('%Y-%m-%d')}.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(f"# Email Draft Report — {datetime.now().strftime('%Y-%m-%d')}\n\n")
        f.write(f"**Model**: {model_name}\n")
        f.write(f"**Emails scanned**: {len(emails)}\n")
        f.write(f"**Drafted**: {drafted}\n")
        f.write(f"**Failed**: {failed}\n")
    print(f"  ✓ Report saved: {report_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="📬 Email Auto-Drafter — AI-powered draft responses in your style",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--hours", type=int, default=24,
                        help="Look back N hours for emails (default: 24)")
    parser.add_argument("--model", type=str, default="gemini-2.0-flash",
                        help="Gemini model name (default: gemini-2.0-flash)")
    parser.add_argument("--api-key", type=str, default=None,
                        help="Gemini API key (or set GEMINI_API_KEY env var)")
    parser.add_argument("--style-db", type=str, default=None,
                        help="Path to style database JSON")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview which emails need response without drafting")
    parser.add_argument("--output-dir", type=str, default=".tmp/email-drafter",
                        help="Output directory for reports")
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    # Resolve paths
    script_dir = Path(__file__).parent.resolve()
    creds_path = args.credentials or str(script_dir / "credentials.json")
    token_path = str(script_dir / "token.json")

    if not args.style_db:
        args.style_db = str(script_dir.parent / ".agent" / "skills" /
                            "email-organizer" / "data" / "email_style_db.json")

    # API key from .env fallback
    env_path = script_dir.parent / ".env"
    if not args.api_key and not os.environ.get("GEMINI_API_KEY") and env_path.exists():
        with open(env_path, "r") as f:
            for line in f:
                if line.startswith("GEMINI_API_KEY="):
                    os.environ["GEMINI_API_KEY"] = line.split("=", 1)[1].strip().strip("'\"")

    api_key = args.api_key or os.environ.get("GEMINI_API_KEY", "")
    if not api_key and not args.dry_run:
        print(f"\n{c.RED}[ERROR] Gemini API key required.{c.RESET}")
        print("  Set GEMINI_API_KEY env var or use --api-key flag")
        print("  Get a key at: https://aistudio.google.com/apikey")
        sys.exit(1)

    print(f"\n{c.BOLD}📬  Email Auto-Drafter{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    # Auth
    print(f"\n{c.CYAN}Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}✓ Authenticated{c.RESET}")

    # Load style DB
    style_db = load_style_db(args.style_db)
    n_examples = len(style_db.get("examples", []))
    print(f"  {c.GREEN}✓ Style DB loaded ({n_examples} examples){c.RESET}")

    # Run
    run_drafter(service, style_db, args.hours, args.model,
                api_key, args.dry_run, args.output_dir, c)

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
