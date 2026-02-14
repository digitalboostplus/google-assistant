#!/usr/bin/env python3
"""
Email Composer
--------------
Compose new outbound emails from natural language intent.
Resolves recipients from contacts, pulls thread context,
applies templates, and matches writing style.

Usage:
    python compose_email.py --intent "Send Gordie an update about the KSOA website changes" --dry-run
    python compose_email.py --intent "Thank Alice for the project proposal" --dry-run
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

from execution.gmail_utils import (
    authenticate, parse_email_address, extract_sender_name,
    Color, NO_COLOR, load_env_key, get_default_paths, load_json,
    get_user_email, fetch_emails_batch,
)
from execution.data_stores import (
    load_contacts, load_templates, save_templates,
)

try:
    import google.generativeai as genai
except ImportError:
    print("[ERROR] Missing google-generativeai. Install with: pip install google-generativeai")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Recipient Resolution
# ---------------------------------------------------------------------------

def resolve_recipient(intent: str, contacts_data: dict) -> dict | None:
    """Resolve a recipient from the intent string using contact data.

    Matches against display names and email addresses.
    Returns the best-matching contact or None.
    """
    contacts = contacts_data.get("contacts", {})
    if not contacts:
        return None

    intent_lower = intent.lower()

    # Score each contact by name match
    best_match = None
    best_score = 0

    for email, profile in contacts.items():
        score = 0
        display_name = profile.get("display_name", "").lower()
        first_name = display_name.split()[0] if display_name else ""

        # Exact name mention
        if display_name and display_name in intent_lower:
            score += 10
        elif first_name and first_name in intent_lower:
            score += 7

        # Email mention
        if email.lower() in intent_lower:
            score += 10

        # Project/topic overlap
        for project in profile.get("projects", []):
            if project.lower() in intent_lower:
                score += 3
        for topic in profile.get("topics", []):
            if topic.lower() in intent_lower:
                score += 2

        if score > best_score:
            best_score = score
            best_match = {**profile, "email": email}

    return best_match if best_score > 0 else None


# ---------------------------------------------------------------------------
# Thread Context
# ---------------------------------------------------------------------------

def get_recent_thread_context(service, recipient_email: str,
                              max_threads: int = 3, max_chars: int = 4000) -> str:
    """Pull recent thread context with a specific recipient."""
    query = f"from:{recipient_email} OR to:{recipient_email} newer_than:30d"

    try:
        results = service.users().threads().list(
            userId="me", q=query, maxResults=max_threads
        ).execute()
        threads = results.get("threads", [])
    except Exception:
        return ""

    if not threads:
        return ""

    context_parts = []
    total_chars = 0

    for thread_ref in threads[:max_threads]:
        try:
            thread = service.users().threads().get(
                userId="me", id=thread_ref["id"], format="metadata",
                metadataHeaders=["From", "Subject", "Date"]
            ).execute()
            messages = thread.get("messages", [])
            if messages:
                headers = {h["name"].lower(): h["value"]
                           for h in messages[-1].get("payload", {}).get("headers", [])}
                subject = headers.get("subject", "(no subject)")
                snippet = messages[-1].get("snippet", "")[:200]
                entry = f"- {subject}: {snippet}"
                if total_chars + len(entry) < max_chars:
                    context_parts.append(entry)
                    total_chars += len(entry)
        except Exception:
            pass
        time.sleep(0.1)

    return "\n".join(context_parts)


# ---------------------------------------------------------------------------
# Style Loading
# ---------------------------------------------------------------------------

def load_style_db(nfs_path: str = None) -> dict:
    """Load the email style database."""
    paths_to_try = []
    if nfs_path:
        paths_to_try.append(os.path.join(nfs_path, "email_style_db.json"))

    script_dir = Path(__file__).parent.resolve()
    paths_to_try.append(str(script_dir.parent / ".agent" / "skills" /
                            "email-organizer" / "data" / "email_style_db.json"))

    for path in paths_to_try:
        if os.path.exists(path):
            return load_json(path, {})
    return {}


# ---------------------------------------------------------------------------
# Template System
# ---------------------------------------------------------------------------

def find_matching_template(intent: str, templates_data: dict) -> dict | None:
    """Find the best matching template for the given intent."""
    templates = templates_data.get("templates", [])
    if not templates:
        return None

    intent_lower = intent.lower()
    best_match = None
    best_score = 0

    for template in templates:
        score = 0
        name = template.get("name", "").lower()
        category = template.get("category", "").lower()

        # Name match
        for word in name.split():
            if word in intent_lower:
                score += 2

        # Category match
        if category in intent_lower:
            score += 3

        if score > best_score:
            best_score = score
            best_match = template

    return best_match if best_score >= 2 else None


# ---------------------------------------------------------------------------
# Composition via Gemini
# ---------------------------------------------------------------------------

def compose_email(intent: str, recipient: dict, thread_context: str,
                  style_db: dict, template: dict | None,
                  api_key: str, model_name: str = "gemini-2.0-flash") -> dict:
    """Compose an email using Gemini with full context.

    Returns:
        {"subject": str, "body": str}
    """
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    profile = style_db.get("style_profile", {})

    # Build prompt
    recipient_context = ""
    if recipient:
        recipient_context = f"""
RECIPIENT PROFILE:
- Name: {recipient.get('display_name', 'Unknown')}
- Email: {recipient.get('email', '')}
- Relationship: {recipient.get('relationship', 'unknown')}
- Projects: {', '.join(recipient.get('projects', []))}
- Communication style: {'casual' if recipient.get('communication_frequency') == 'weekly' else 'professional'}
"""

    thread_section = ""
    if thread_context:
        thread_section = f"\nRECENT CONVERSATION CONTEXT:\n{thread_context}\n"

    template_section = ""
    if template:
        template_section = f"""
TEMPLATE TO USE (adapt as needed):
Subject: {template.get('subject_template', '')}
Body: {template.get('body_template', '')}
"""

    style_section = ""
    if profile:
        style_section = f"""
WRITING STYLE:
- Tone: {profile.get('tone', 'professional-casual')}
- Greetings: {', '.join(profile.get('common_greetings', ['Hey'])[:3])}
- Sign-offs: {', '.join(profile.get('common_signoffs', ['Thanks'])[:3])}
- Avg length: ~{profile.get('avg_length_words', 80)} words
"""

    # Get example emails from style DB
    examples = style_db.get("examples", [])
    examples_text = ""
    if examples:
        for ex in examples[:2]:
            examples_text += f"\n--- Example ({ex.get('category', 'general')}) ---\n"
            examples_text += f"Subject: {ex.get('subject', '')}\n"
            examples_text += f"{ex.get('body', '')[:400]}\n"

    prompt = f"""You are composing an email on behalf of Brian Acquisto.

INTENT: {intent}
{recipient_context}
{thread_section}
{template_section}
{style_section}

STYLE EXAMPLES:
{examples_text}

INSTRUCTIONS:
1. Generate both a subject line and email body
2. Match Brian's writing style from the examples
3. Be concise (~{profile.get('avg_length_words', 80)} words)
4. Use natural greetings and sign-offs matching the style
5. {'Use casual tone for this recipient' if recipient and recipient.get('relationship') in ('personal', 'client') else 'Use professional tone'}
6. Sign off as Brian

Return ONLY a JSON object with "subject" and "body" keys. No markdown, no explanation."""

    try:
        response = model.generate_content(prompt)
        text = response.text.strip()
        # Try to parse JSON
        if text.startswith("```"):
            text = re.sub(r"```\w*\n?", "", text).strip()
        result = json.loads(text)
        return {
            "subject": result.get("subject", ""),
            "body": result.get("body", ""),
        }
    except (json.JSONDecodeError, Exception) as e:
        # Fallback: try to extract from raw text
        lines = response.text.strip().split("\n") if hasattr(response, 'text') else []
        return {
            "subject": f"Re: {intent[:50]}",
            "body": response.text if hasattr(response, 'text') else f"Error composing email: {e}",
        }


# ---------------------------------------------------------------------------
# Draft Creation
# ---------------------------------------------------------------------------

def create_compose_draft(service, to_email: str, subject: str, body: str,
                         c=Color) -> bool:
    """Create a Gmail draft for a new composition."""
    try:
        message = MIMEText(body)
        message["to"] = to_email
        message["subject"] = subject

        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

        service.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}}
        ).execute()
        return True
    except Exception as e:
        print(f"  {c.RED}Draft creation failed: {e}{c.RESET}")
        return False


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_compose(service, intent: str, api_key: str,
                model_name: str = "gemini-2.0-flash",
                nfs_path: str = None, dry_run: bool = False,
                c=None) -> dict | None:
    """Main compose pipeline.

    Returns dict with subject, body, recipient info or None on failure.
    """
    if c is None:
        c = Color

    print(f"\n{c.BOLD}Composing email...{c.RESET}")
    print(f"  Intent: {c.CYAN}{intent}{c.RESET}")

    # Step 1: Resolve recipient
    print(f"\n{c.CYAN}[1/4] Resolving recipient...{c.RESET}")
    contacts_data = load_contacts(nfs_path)
    recipient = resolve_recipient(intent, contacts_data)

    if recipient:
        print(f"  {c.GREEN}Found: {recipient.get('display_name', '?')} "
              f"<{recipient.get('email', '?')}>{c.RESET}")
        if recipient.get("is_vip"):
            print(f"  {c.YELLOW}VIP contact{c.RESET}")
    else:
        print(f"  {c.YELLOW}No matching contact found. "
              f"Specify recipient email in intent.{c.RESET}")

    # Step 2: Pull thread context
    print(f"\n{c.CYAN}[2/4] Pulling conversation context...{c.RESET}")
    thread_context = ""
    if recipient:
        thread_context = get_recent_thread_context(service, recipient["email"])
        if thread_context:
            print(f"  {c.GREEN}Found recent conversation context{c.RESET}")
        else:
            print(f"  {c.DIM}No recent conversations found{c.RESET}")

    # Step 3: Find template
    print(f"\n{c.CYAN}[3/4] Checking templates...{c.RESET}")
    templates_data = load_templates(nfs_path)
    template = find_matching_template(intent, templates_data)
    if template:
        print(f"  {c.GREEN}Using template: {template.get('name', '?')}{c.RESET}")
    else:
        print(f"  {c.DIM}No matching template, composing from scratch{c.RESET}")

    # Step 4: Compose via AI
    print(f"\n{c.CYAN}[4/4] Generating email with AI...{c.RESET}")
    style_db = load_style_db(nfs_path)
    result = compose_email(intent, recipient, thread_context, style_db,
                           template, api_key, model_name)

    if not result or not result.get("body"):
        print(f"  {c.RED}Composition failed{c.RESET}")
        return None

    # Preview
    print(f"\n{c.BOLD}  Preview{c.RESET}")
    print(f"  {'─' * 50}")
    to_email = recipient["email"] if recipient else "(unknown)"
    to_name = recipient.get("display_name", "") if recipient else ""
    print(f"  {c.BOLD}To:{c.RESET} {to_name} <{to_email}>")
    print(f"  {c.BOLD}Subject:{c.RESET} {result['subject']}")
    print(f"  {'─' * 50}")
    print(f"  {result['body']}")
    print(f"  {'─' * 50}")

    if dry_run:
        print(f"\n  {c.YELLOW}[DRY RUN] Would create draft{c.RESET}")
        return result

    if not recipient:
        print(f"\n  {c.RED}Cannot create draft without recipient.{c.RESET}")
        return result

    # Create draft
    if create_compose_draft(service, to_email, result["subject"], result["body"], c):
        print(f"\n  {c.GREEN}Draft created! Open Gmail Drafts to review.{c.RESET}")

        # Update template usage
        if template:
            template["usage_count"] = template.get("usage_count", 0) + 1
            template["last_used"] = datetime.now(timezone.utc).isoformat()
            save_templates(templates_data, nfs_path)

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Email Composer — AI-powered outbound email composition",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python compose_email.py --intent "Send Gordie an update about KSOA website changes" --dry-run
  python compose_email.py --intent "Thank Alice for the project proposal"
  python compose_email.py --intent "Ask Gordie about the next board meeting date"
        """,
    )
    parser.add_argument("--intent", type=str, required=True,
                        help="Natural language description of the email to compose")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview without creating draft")
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--model", type=str, default="gemini-2.0-flash")
    parser.add_argument("--nfs-path", type=str, default=None)
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()
    c = NO_COLOR if args.no_color else Color

    creds_path, token_path = get_default_paths()
    if args.credentials:
        creds_path = args.credentials

    api_key = args.api_key or load_env_key("GEMINI_API_KEY")
    if not api_key:
        print(f"{c.RED}Gemini API key required. Set GEMINI_API_KEY or use --api-key{c.RESET}")
        sys.exit(1)

    print(f"\n{c.BOLD}Email Composer{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    scopes = [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
    ]
    service = authenticate(creds_path, token_path, scopes)
    print(f"  {c.GREEN}Authenticated{c.RESET}")

    run_compose(service, args.intent, api_key, args.model,
                args.nfs_path, args.dry_run, c)

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
