#!/usr/bin/env python3
"""
Gmail Inbox Organizer
---------------------
Multi-phase script that audits emails, proposes a label taxonomy,
creates/deletes Gmail labels, and applies labels to all emails.

Phase 1 (--audit):   Fetch all emails since a date, analyze patterns, generate report
Phase 2 (--organize): Create labels, delete unused, apply labels to emails

Requirements:
    pip install google-auth-oauthlib google-api-python-client

Setup:
    1. Enable Gmail API in Google Cloud Console
    2. Create OAuth 2.0 Desktop credentials
    3. Download credentials.json to this directory
    4. Delete token.json if upgrading from readonly scope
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

# ---------------------------------------------------------------------------
# Google API imports
# ---------------------------------------------------------------------------
try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from execution.logger import log_action, track_interest
except ImportError:
    print("\n[ERROR] Missing dependencies. Install them with:")
    print("  pip install google-auth-oauthlib google-api-python-client\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
# Need modify + labels scopes to create labels and apply them
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.labels",
]

# Gmail system labels that should NEVER be deleted
SYSTEM_LABELS = {
    "INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "UNREAD",
    "IMPORTANT", "CHAT", "CATEGORY_PERSONAL", "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
}

# ANSI color codes
class Color:
    RED = "\033[91m"
    YELLOW = "\033[93m"
    GREEN = "\033[92m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    MAGENTA = "\033[95m"
    WHITE = "\033[97m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"
    UNDERLINE = "\033[4m"

NO_COLOR = type("NoColor", (), {k: "" for k in dir(Color) if not k.startswith("_")})()

# ---------------------------------------------------------------------------
# Label Rules Engine
# ---------------------------------------------------------------------------
# Each rule matches emails and assigns a label.
# Rules are evaluated in order; an email can get MULTIPLE labels.
# Fields:
#   label            - Gmail label to apply (/ = nesting)
#   from_contains    - list of substrings to match in From header (OR logic)
#   from_domain      - list of sender domains to match (OR logic)
#   subject_contains - list of substrings to match in Subject (OR logic)
#   subject_not      - list of substrings that EXCLUDE the match
#   has_label        - list of Gmail label IDs that must be present (OR logic)
#   body_contains    - list of substrings to match in body/snippet (OR logic)

# Default path for external rules JSON (auto-discovered relative to repo root)
_RULES_JSON_DEFAULT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ".agent", "skills", "email-organizer", "data", "rules.json",
)


def load_rules(rules_path: str | None = None) -> list[dict]:
    """Load label rules from an external JSON file.

    Resolution order:
      1. Explicit *rules_path* (from --rules flag)
      2. Auto-discovered .agent/skills/email-organizer/data/rules.json
      3. Built-in LABEL_RULES_BUILTIN fallback
    """
    paths_to_try = []
    if rules_path:
        paths_to_try.append(rules_path)
    paths_to_try.append(_RULES_JSON_DEFAULT)

    for p in paths_to_try:
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    rules = json.load(f)
                print(f"  Loaded {len(rules)} rules from {p}")
                return rules
            except (json.JSONDecodeError, OSError) as exc:
                print(f"  Warning: Failed to load {p}: {exc}")

    print("  Using built-in rules (no external rules.json found)")
    return list(LABEL_RULES_BUILTIN)


LABEL_RULES_BUILTIN = [
    # ── Referee365 ──────────────────────────────────────────────
    {
        "label": "Referee365/Documents",
        "subject_contains": ["[Referee365]"],
    },
    {
        "label": "Referee365/Marketing",
        "from_contains": ["referee365"],
        "subject_not": ["[Referee365]"],
    },

    # ── KSOA ────────────────────────────────────────────────────
    {
        "label": "KSOA/Form Submissions",
        "subject_contains": [
            "KSOA Join Form", "KSOA Registration",
            "KSOA Getting Started", "KSOA Renewal Form",
        ],
    },
    {
        "label": "KSOA/Client Comms",
        "from_contains": [
            "gordie", "wetmore", "patrick", "crider",
            "chad mcfarland",
        ],
    },
    {
        "label": "KSOA/Notifications",
        "from_domain": ["mail.ksoasports.com", "ksoasports.com"],
        "subject_not": [
            "KSOA Join Form", "KSOA Registration",
            "KSOA Getting Started", "KSOA Renewal Form",
        ],
    },

    # ── Business ────────────────────────────────────────────────
    {
        "label": "Business/DigitalBoost",
        "from_contains": ["digitalboost", "dtxent"],
    },
    {
        "label": "Business/HighLevel",
        "from_contains": ["highlevel", "gohighlevel", "ghl university"],
        "from_domain": ["gohighlevel.com", "hlpt.app"],
    },

    # ── Dev / Platform ──────────────────────────────────────────
    {
        "label": "Dev/Stripe",
        "from_domain": ["stripe.com"],
    },
    {
        "label": "Dev/GitHub",
        "from_domain": ["github.com"],
    },
    {
        "label": "Dev/Google Cloud",
        "from_contains": [
            "google cloud", "firebase", "google workspace",
        ],
        "from_domain": ["google.com"],
    },
    {
        "label": "Dev/Platform",
        "from_domain": ["openai.com", "termly.io", "heroku.com", "alpaca.markets"],
        "from_contains": ["claude team", "supabase", "anthropic"],
    },

    # ── Learning / Newsletters ──────────────────────────────────
    {
        "label": "Learning/AI & Tech",
        "from_contains": [
            "vibe marketer", "vibemarke", "jimmy chan", "thetip.ai",
            "jack roberts", "antigravity", "closebot", "team lindy",
            "ability.ai", "jonathan mast", "prompt edge",
        ],
    },
    {
        "label": "Learning/Marketing",
        "from_contains": [
            "neil patel", "neilpatel", "aleric heck", "vidiq",
            "aaron fletcher", "manick bhan", "nick saraev",
            "rahul alim", "antonio", "tubelab", "ani manian",
            "eugene kadzin", "adam mcinnes", "charles floyd",
            "custom creatives", "customcreatives", "uphex",
        ],
    },
    {
        "label": "Learning/Business",
        "from_contains": [
            "jordan lee", "sam carlson", "matt deseno",
            "pat @ starter", "starter story",
        ],
        "from_domain": ["straightlinead.com"],
    },
    {
        "label": "Learning/Courses",
        "from_contains": ["coursera", "thrivecart"],
        "from_domain": ["m.learn.coursera.org", "coursera.org"],
    },

    # ── Tools / Products ────────────────────────────────────────
    {
        "label": "Tools/Product Updates",
        "from_contains": [
            "replit", "heygen", "createstudio", "sportradar",
            "namecheap", "mobbin", "pixabay", "fidan alizada",
            "team blink",
        ],
    },

    # ── Transactions ────────────────────────────────────────────
    {
        "label": "Purchases/Receipts",
        "subject_contains": [
            "order confirmation", "receipt", "purchase", "you got",
            "payment confirmation",
        ],
    },
    {
        "label": "Accounts/Billing",
        "subject_contains": [
            "auto-renewal", "billing", "subscription renew",
            "payment due", "invoice",
        ],
    },

    # ── Travel ──────────────────────────────────────────────────
    {
        "label": "Travel/Rental Cars",
        "from_domain": ["e.avis.com", "e.budget.com"],
        "from_contains": ["avis", "budget"],
    },

    # ── HR / Benefits ───────────────────────────────────────────
    {
        "label": "HR/Benefits",
        "from_contains": ["nuesynergy"],
        "subject_contains": ["section 125", "plan document", "benefits"],
    },

    # ── Personal / Misc ────────────────────────────────────────
    {
        "label": "Real Estate",
        "from_contains": ["zillow"],
        "from_domain": ["zillow.com"],
    },
]


def email_matches_rule(email: dict, rule: dict) -> bool:
    """Check if an email matches a labeling rule."""
    sender = email["from"].lower()
    sender_domain = ""
    domain_match = re.search(r"@([\w.-]+)", sender)
    if domain_match:
        sender_domain = domain_match.group(1).lower()

    subject = email["subject"].lower()
    snippet = email.get("snippet", "").lower()
    labels = email.get("labels", [])

    # --- from_contains (OR) ---
    if "from_contains" in rule:
        if not any(fc in sender for fc in rule["from_contains"]):
            # If from_domain is also specified, treat them as OR
            if "from_domain" not in rule:
                return False

    # --- from_domain (OR) ---
    if "from_domain" in rule:
        domain_ok = any(fd in sender_domain for fd in rule["from_domain"])
        if "from_contains" in rule:
            from_ok = any(fc in sender for fc in rule["from_contains"])
            if not domain_ok and not from_ok:
                return False
        else:
            if not domain_ok:
                return False

    # --- subject_contains (OR) ---
    if "subject_contains" in rule:
        if not any(sc in subject for sc in rule["subject_contains"]):
            return False

    # --- subject_not (exclusion) ---
    if "subject_not" in rule:
        if any(sn in subject for sn in rule["subject_not"]):
            return False

    # --- has_label (OR) ---
    if "has_label" in rule:
        if not any(hl in labels for hl in rule["has_label"]):
            return False

    # --- body_contains (OR) ---
    if "body_contains" in rule:
        if not any(bc in snippet for bc in rule["body_contains"]):
            return False

    # Must have matched at least one positive condition
    positive_keys = {"from_contains", "from_domain", "subject_contains", "has_label", "body_contains"}
    if not any(k in rule for k in positive_keys):
        return False

    return True


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate(credentials_path: str, token_path: str, scopes: list = None) -> object:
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
                print("  Token refresh failed, re-authenticating...")
                creds = None

        if not creds:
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
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())
        print("  Token saved for future use.")

    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------------------
# Email Fetching (paginated)
# ---------------------------------------------------------------------------

def fetch_all_emails(service, since_date: str = None, max_per_page: int = 500, c=Color, query: str = None):
    """Fetch ALL emails since a date or matching a query, with pagination."""
    if query is None:
        query = f"after:{since_date}"
    print(f"  Query: {query}")

    all_messages = []
    page_token = None
    page = 0

    while True:
        page += 1
        sys.stdout.write(f"\r  Listing page {page}...")
        sys.stdout.flush()

        kwargs = {"userId": "me", "q": query, "maxResults": max_per_page}
        if page_token:
            kwargs["pageToken"] = page_token

        results = service.users().messages().list(**kwargs).execute()
        messages = results.get("messages", [])
        all_messages.extend(messages)

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"\r  Found {len(all_messages)} message(s) across {page} page(s)")

    if not all_messages:
        return []

    # Fetch details for each message
    emails = []
    total = len(all_messages)
    for i, msg_ref in enumerate(all_messages, 1):
        if i % 10 == 0 or i == total:
            sys.stdout.write(f"\r  Fetching email details {i}/{total}...")
            sys.stdout.flush()

        try:
            msg = service.users().messages().get(
                userId="me", id=msg_ref["id"], format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date", "Cc"]
            ).execute()
            emails.append(parse_email_metadata(msg))
        except Exception as e:
            print(f"\n  Warning: Failed to fetch message {msg_ref['id']}: {e}")

        # Rate limiting — be gentle with the API
        if i % 50 == 0:
            time.sleep(0.5)

    print()
    return emails


def parse_email_metadata(msg: dict) -> dict:
    """Parse a Gmail API metadata-format message into a clean dict."""
    headers = {}
    for h in msg.get("payload", {}).get("headers", []):
        headers[h["name"].lower()] = h["value"]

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
        "labels": labels,
        "is_unread": "UNREAD" in labels,
        "is_starred": "STARRED" in labels,
        "is_important": "IMPORTANT" in labels,
    }


def extract_sender_name(from_str: str) -> str:
    """Extract readable name from 'Name <email>' format."""
    match = re.match(r'"?([^"<]+)"?\s*<', from_str)
    if match:
        return match.group(1).strip()
    return from_str.split("@")[0] if "@" in from_str else from_str


def extract_sender_domain(from_str: str) -> str:
    """Extract domain from sender email."""
    match = re.search(r"@([\w.-]+)", from_str)
    return match.group(1).lower() if match else "unknown"


# ---------------------------------------------------------------------------
# Phase 1: Audit
# ---------------------------------------------------------------------------

def run_audit(service, emails: list[dict], output_dir: str, c=Color,
              label_rules: list[dict] | None = None):
    """Analyze email patterns and generate audit report."""
    label_rules = label_rules or LABEL_RULES_BUILTIN
    print(f"\n{c.CYAN}[Audit] Analyzing {len(emails)} emails...{c.RESET}")

    # Sender frequency
    sender_counts = Counter()
    domain_counts = Counter()
    subject_patterns = Counter()
    label_counts = Counter()

    for e in emails:
        name = extract_sender_name(e["from"])
        domain = extract_sender_domain(e["from"])
        sender_counts[name] += 1
        domain_counts[domain] += 1

        # Track existing labels
        for label in e["labels"]:
            if label not in SYSTEM_LABELS:
                label_counts[label] += 1

    # Match emails against rules
    rule_matches = defaultdict(list)
    unmatched = []
    for e in emails:
        matched = False
        for rule in label_rules:
            if email_matches_rule(e, rule):
                rule_matches[rule["label"]].append(e)
                matched = True
        if not matched:
            unmatched.append(e)

    # Get current custom labels
    print(f"  {c.GREEN}✓ Pattern analysis complete{c.RESET}")

    # Console summary
    print(f"\n{c.BOLD}  📊 Audit Summary{c.RESET}")
    print(f"  {'─' * 50}")
    print(f"  Total emails analyzed: {c.BOLD}{len(emails)}{c.RESET}")
    print(f"  Unique senders:        {len(sender_counts)}")
    print(f"  Unique domains:        {len(domain_counts)}")
    print()

    print(f"  {c.BOLD}Top 15 Senders:{c.RESET}")
    for name, count in sender_counts.most_common(15):
        bar = "█" * min(count, 30)
        print(f"    {count:4d}  {bar}  {name}")
    print()

    print(f"  {c.BOLD}Proposed Labels → Match Counts:{c.RESET}")
    for label_name in sorted(rule_matches.keys()):
        count = len(rule_matches[label_name])
        color = c.GREEN if count > 0 else c.DIM
        print(f"    {color}{count:4d}  {label_name}{c.RESET}")
    print(f"    {c.YELLOW}{len(unmatched):4d}  (unmatched){c.RESET}")
    print()

    # Generate markdown report
    report_path = _generate_audit_report(
        emails, sender_counts, domain_counts, rule_matches, unmatched, output_dir
    )
    print(f"  {c.GREEN}✓ Audit report saved: {report_path}{c.RESET}")

    return rule_matches, unmatched


def _generate_audit_report(
    emails, sender_counts, domain_counts, rule_matches, unmatched, output_dir
):
    """Generate a markdown audit report."""
    os.makedirs(output_dir, exist_ok=True)
    filepath = os.path.join(output_dir, f"audit-{datetime.now().strftime('%Y-%m-%d')}.md")

    lines = []
    lines.append("# 📊 Gmail Inbox Audit Report")
    lines.append(f"> Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"> Emails analyzed: {len(emails)}")
    lines.append("")

    # Summary
    lines.append("## Summary")
    lines.append("")
    lines.append(f"| Metric | Count |")
    lines.append(f"|--------|-------|")
    lines.append(f"| Total emails | {len(emails)} |")
    lines.append(f"| Unique senders | {len(sender_counts)} |")
    lines.append(f"| Unique domains | {len(domain_counts)} |")
    lines.append(f"| Matched by rules | {len(emails) - len(unmatched)} |")
    lines.append(f"| Unmatched | {len(unmatched)} |")
    lines.append("")

    # Proposed Labels
    lines.append("## Proposed Label Distribution")
    lines.append("")
    lines.append("| Label | Emails | % |")
    lines.append("|-------|--------|---|")
    for label_name in sorted(rule_matches.keys()):
        count = len(rule_matches[label_name])
        pct = (count / len(emails) * 100) if emails else 0
        lines.append(f"| {label_name} | {count} | {pct:.1f}% |")
    pct_un = (len(unmatched) / len(emails) * 100) if emails else 0
    lines.append(f"| *(unmatched)* | {len(unmatched)} | {pct_un:.1f}% |")
    lines.append("")

    # Top senders
    lines.append("## Top 30 Senders")
    lines.append("")
    lines.append("| # | Sender | Count |")
    lines.append("|---|--------|-------|")
    for i, (name, count) in enumerate(sender_counts.most_common(30), 1):
        name = name.replace("|", "\\|")
        lines.append(f"| {i} | {name} | {count} |")
    lines.append("")

    # Top domains
    lines.append("## Top 20 Domains")
    lines.append("")
    lines.append("| Domain | Count |")
    lines.append("|--------|-------|")
    for domain, count in domain_counts.most_common(20):
        lines.append(f"| {domain} | {count} |")
    lines.append("")

    # Unmatched emails
    if unmatched:
        lines.append("## Unmatched Emails")
        lines.append("> These emails didn't match any rule. Consider adding rules for frequent patterns.")
        lines.append("")
        lines.append("| From | Subject | Date |")
        lines.append("|------|---------|------|")
        for e in unmatched[:50]:  # cap at 50
            sender = extract_sender_name(e["from"]).replace("|", "\\|")[:30]
            subj = e["subject"].replace("|", "\\|")[:50]
            date_str = e["date"].strftime("%Y-%m-%d")
            lines.append(f"| {sender} | {subj} | {date_str} |")
        if len(unmatched) > 50:
            lines.append(f"| ... | *({len(unmatched) - 50} more)* | |")
    lines.append("")

    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return filepath


# ---------------------------------------------------------------------------
# Phase 2: Organize
# ---------------------------------------------------------------------------

def get_existing_labels(service) -> dict:
    """Get all existing Gmail labels. Returns {name: id} dict."""
    results = service.users().labels().list(userId="me").execute()
    labels = results.get("labels", [])
    return {l["name"]: l["id"] for l in labels}


def create_label(service, name: str, dry_run: bool = False, c=Color) -> str | None:
    """Create a Gmail label. Returns label ID."""
    if dry_run:
        print(f"    {c.DIM}[DRY RUN] Would create label: {name}{c.RESET}")
        return None

    body = {
        "name": name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    try:
        result = service.users().labels().create(userId="me", body=body).execute()
        print(f"    {c.GREEN}✓ Created: {name} (id: {result['id']}){c.RESET}")
        return result["id"]
    except Exception as e:
        if "already exists" in str(e).lower():
            print(f"    {c.YELLOW}⚠ Already exists: {name}{c.RESET}")
            return None
        print(f"    {c.RED}✗ Failed to create {name}: {e}{c.RESET}")
        return None


def delete_label(service, label_id: str, label_name: str, dry_run: bool = False, c=Color):
    """Delete a Gmail label."""
    if dry_run:
        print(f"    {c.DIM}[DRY RUN] Would delete label: {label_name}{c.RESET}")
        return

    try:
        service.users().labels().delete(userId="me", id=label_id).execute()
        print(f"    {c.GREEN}✓ Deleted: {label_name}{c.RESET}")
    except Exception as e:
        print(f"    {c.RED}✗ Failed to delete {label_name}: {e}{c.RESET}")


def apply_labels_batch(service, message_ids: list[str], add_label_ids: list[str],
                       dry_run: bool = False, c=Color):
    """Apply labels to multiple messages using batchModify."""
    if not message_ids or not add_label_ids:
        return

    if dry_run:
        print(f"    {c.DIM}[DRY RUN] Would label {len(message_ids)} emails{c.RESET}")
        return

    # Gmail batchModify supports up to 1000 messages at a time
    batch_size = 1000
    for start in range(0, len(message_ids), batch_size):
        batch = message_ids[start:start + batch_size]
        body = {
            "ids": batch,
            "addLabelIds": add_label_ids,
        }
        try:
            service.users().messages().batchModify(userId="me", body=body).execute()
        except Exception as e:
            print(f"    {c.RED}✗ Batch label failed: {e}{c.RESET}")
            # Fall back to individual labeling
            for msg_id in batch:
                try:
                    service.users().messages().modify(
                        userId="me", id=msg_id,
                        body={"addLabelIds": add_label_ids}
                    ).execute()
                except Exception as e2:
                    pass  # silently continue


def run_organize(service, emails: list[dict], rule_matches: dict,
                 delete_unused: bool = False, dry_run: bool = False, c=Color, nfs_path: str = None):
    """Create labels and apply them to emails."""
    print(f"\n{c.BOLD}{'[DRY RUN] ' if dry_run else ''}Organizing inbox...{c.RESET}")

    # Step 1: Get existing labels
    print(f"\n{c.CYAN}  [1/4] Checking existing labels...{c.RESET}")
    existing_labels = get_existing_labels(service)
    custom_labels = {n: lid for n, lid in existing_labels.items()
                     if lid not in SYSTEM_LABELS and not lid.startswith("CATEGORY_")}
    print(f"    Found {len(custom_labels)} custom label(s)")

    # Step 2: Create needed labels
    print(f"\n{c.CYAN}  [2/4] Creating labels...{c.RESET}")
    needed_labels = set(rule_matches.keys())
    label_name_to_id = dict(existing_labels)  # copy

    for label_name in sorted(needed_labels):
        if label_name not in existing_labels:
            new_id = create_label(service, label_name, dry_run, c)
            if new_id:
                label_name_to_id[label_name] = new_id
        else:
            print(f"    {c.DIM}✓ Exists: {label_name}{c.RESET}")

    # Refresh label map after creation
    if not dry_run:
        label_name_to_id = {n: lid for n, lid in get_existing_labels(service).items()}

    # Step 3: Delete unused custom labels (if requested)
    if delete_unused:
        print(f"\n{c.CYAN}  [3/4] Cleaning unused labels...{c.RESET}")
        # Check which custom labels have 0 matching emails
        for label_name, label_id in custom_labels.items():
            if label_name not in needed_labels:
                # Check if any emails have this label
                try:
                    result = service.users().messages().list(
                        userId="me", labelIds=[label_id], maxResults=1
                    ).execute()
                    count = result.get("resultSizeEstimate", 0)
                    if count == 0:
                        delete_label(service, label_id, label_name, dry_run, c)
                    else:
                        print(f"    {c.DIM}  Keeping: {label_name} ({count} emails){c.RESET}")
                except Exception:
                    pass
    else:
        print(f"\n{c.CYAN}  [3/4] Skipping label cleanup (use --delete-unused to enable){c.RESET}")

    # Step 4: Apply labels to emails
    print(f"\n{c.CYAN}  [4/4] Applying labels to emails...{c.RESET}")
    total_labeled = 0

    for label_name in sorted(rule_matches.keys()):
        matched_emails = rule_matches[label_name]
        if not matched_emails:
            continue

        label_id = label_name_to_id.get(label_name)
        if not label_id and not dry_run:
            print(f"    {c.YELLOW}⚠ No label ID for {label_name}, skipping{c.RESET}")
            continue

        message_ids = [e["id"] for e in matched_emails]
        count = len(message_ids)

        if dry_run:
            print(f"    {c.DIM}[DRY RUN] {label_name}: would label {count} emails{c.RESET}")
        else:
            print(f"    Labeling {count} emails → {label_name}...")
            apply_labels_batch(
                service, message_ids, [label_id], dry_run=False, c=c
            )
            print(f"    {c.GREEN}✓ {label_name}: {count} emails labeled{c.RESET}")
            
            # Log action
            if nfs_path:
                details = f"Labeled {count} emails with '{label_name}'"
                # Add sample of subjects in notes for transparency
                subjects = [e.get('subject', '(no subject)')[:50] for e in matched_emails[:5]]
                notes = f"Categories: {label_name}. Sample: " + ", ".join(subjects)
                log_action(nfs_path, "Label Applied", details, notes)
                
                # Track Interest
                unique_domains = set()
                for e in matched_emails:
                    _, addr = _parse_email_address(e.get("from", ""))
                    if "@" in addr:
                        unique_domains.add(addr.split("@")[-1])
                
                for domain in unique_domains:
                    track_interest(nfs_path, domain, f"Matched rule for {label_name}", score=1)

        total_labeled += count
        time.sleep(0.3)  # rate limiting

    print(f"\n  {c.GREEN}{'[DRY RUN] ' if dry_run else ''}✓ Total: {total_labeled} label applications across {len(rule_matches)} categories{c.RESET}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="📂 Gmail Inbox Organizer — Audit, label, and organize your inbox",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Phase 1: Audit emails since Jan 1
  python organize_gmail.py --audit --since 2026-01-01

  # Phase 2: Dry run — see what would change
  python organize_gmail.py --organize --dry-run --since 2026-01-01

  # Phase 2: Apply labels for real
  python organize_gmail.py --organize --since 2026-01-01

  # Both phases + delete unused labels
  python organize_gmail.py --audit --organize --delete-unused --since 2026-01-01

  # Use custom rules file
  python organize_gmail.py --audit --rules .agent/skills/email-organizer/data/rules.json --since 2026-01-01

Setup:
  1. Enable Gmail API at https://console.cloud.google.com/
  2. Create OAuth 2.0 Client ID (Desktop app)
  3. Download credentials.json to the execution/ directory
  4. Delete token.json if upgrading from read-only scope
        """,
    )
    parser.add_argument("--audit", action="store_true", help="Run Phase 1: Analyze emails and generate report")
    parser.add_argument("--organize", action="store_true", help="Run Phase 2: Create labels and apply them")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without making modifications")
    parser.add_argument("--delete-unused", action="store_true", help="Delete custom labels with 0 matching emails")
    parser.add_argument("--since", type=str, default="2026-01-01", help="Start date YYYY-MM-DD (default: 2026-01-01)")
    parser.add_argument("--max-results", type=int, default=500, help="Max emails per API page (default: 500)")
    parser.add_argument("--rules", type=str, default=None, help="Path to rules JSON file (default: auto-discovers .agent/skills/email-organizer/data/rules.json)")
    parser.add_argument("--credentials", type=str, default=None, help="Path to credentials.json")
    parser.add_argument("--output-dir", type=str, default=".tmp/gmail-organize", help="Output directory for reports")
    parser.add_argument("--no-color", action="store_true", help="Disable colored console output")

    args = parser.parse_args()

    if not args.audit and not args.organize:
        parser.error("Specify --audit, --organize, or both")

    # Resolve paths
    script_dir = Path(__file__).parent.resolve()
    creds_path = args.credentials or str(script_dir / "credentials.json")
    token_path = str(script_dir / "token.json")

    c = NO_COLOR if args.no_color else Color

    # Convert since date to Gmail format
    since_date = args.since.replace("-", "/")

    print(f"\n{c.BOLD}📂  Gmail Inbox Organizer{c.RESET}")
    print(f"{c.DIM}{'─' * 45}{c.RESET}")
    if args.dry_run:
        print(f"{c.YELLOW}{c.BOLD}  ⚠  DRY RUN MODE — No changes will be made{c.RESET}")

    # Authenticate
    print(f"\n{c.CYAN}Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}✓ Authenticated{c.RESET}")

    # Fetch emails
    print(f"\n{c.CYAN}Fetching emails since {args.since}...{c.RESET}")
    emails = fetch_all_emails(service, since_date, args.max_results, c)
    print(f"  {c.GREEN}✓ Loaded {len(emails)} emails{c.RESET}")

    if not emails:
        print(f"\n{c.GREEN}No emails found since {args.since}. Nothing to do!{c.RESET}")
        return

    # Load label rules
    print(f"\n{c.CYAN}Loading label rules...{c.RESET}")
    label_rules = load_rules(args.rules)

    # Match all emails against rules
    rule_matches = defaultdict(list)
    unmatched = []
    for e in emails:
        matched = False
        for rule in label_rules:
            if email_matches_rule(e, rule):
                rule_matches[rule["label"]].append(e)
                matched = True
        if not matched:
            unmatched.append(e)

    # Phase 1: Audit
    if args.audit:
        run_audit(service, emails, args.output_dir, c, label_rules=label_rules)

    # Phase 2: Organize
    if args.organize:
        run_organize(service, emails, rule_matches, args.delete_unused, args.dry_run, c)

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
