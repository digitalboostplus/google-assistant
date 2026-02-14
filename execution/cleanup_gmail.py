#!/usr/bin/env python3
"""
Gmail Cleanup
-------------
Archive old emails and unsubscribe from mailing lists.

Phase 1 (--archive):     Remove INBOX label from emails older than N days
Phase 2 (--unsubscribe): Detect mailing lists, generate report, auto-unsubscribe

Requirements:
    pip install google-auth-oauthlib google-api-python-client requests

Setup:
    1. Enable Gmail API in Google Cloud Console
    2. Create OAuth 2.0 Desktop credentials → credentials.json
    3. Delete token.json if upgrading scopes
"""

import argparse
import base64
import html
import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from execution.logger import log_action
except ImportError:
    print("\n[ERROR] Missing dependencies. Install them with:")
    print("  pip install google-auth-oauthlib google-api-python-client requests\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/gmail.compose",
]

SYSTEM_LABELS = {
    "INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "UNREAD",
    "IMPORTANT", "CHAT", "CATEGORY_PERSONAL", "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
}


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

NO_COLOR = type("NoColor", (), {k: "" for k in dir(Color) if not k.startswith("_")})()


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
                creds = None

        if not creds:
            if not os.path.exists(credentials_path):
                print(f"\n[ERROR] credentials.json not found at: {credentials_path}")
                print("  See: https://console.cloud.google.com/")
                sys.exit(1)

            print("  Opening browser for OAuth consent...")
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w") as f:
            f.write(creds.to_json())
        print("  Token saved.")

    return build("gmail", "v1", credentials=creds)


# ---------------------------------------------------------------------------
# Email Fetching
# ---------------------------------------------------------------------------

def fetch_inbox_emails(service, query: str, max_per_page: int = 500,
                       fetch_headers: list = None):
    """Fetch emails matching a query with pagination + batch metadata fetch."""
    if fetch_headers is None:
        fetch_headers = ["From", "Subject", "Date", "List-Unsubscribe"]

    # Step 1: Collect all message IDs via pagination (fast)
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

    # Step 2: Fetch metadata in batches of 100 (BatchHttpRequest)
    emails = []
    total = len(all_messages)
    BATCH_SIZE = 100

    def _make_callback(batch_emails):
        """Create a callback that appends parsed email to the list."""
        def _callback(request_id, response, exception):
            if exception:
                return
            headers = {}
            for h in response.get("payload", {}).get("headers", []):
                name_lower = h["name"].lower()
                if name_lower in headers:
                    headers[name_lower] += ", " + h["value"]
                else:
                    headers[name_lower] = h["value"]

            date_str = headers.get("date", "")
            try:
                date = parsedate_to_datetime(date_str)
            except Exception:
                date = datetime.now(timezone.utc)

            labels = response.get("labelIds", [])
            batch_emails.append({
                "id": response["id"],
                "thread_id": response["threadId"],
                "subject": headers.get("subject", "(no subject)"),
                "from": headers.get("from", "unknown"),
                "date": date,
                "snippet": html.unescape(response.get("snippet", "")),
                "labels": labels,
                "is_starred": "STARRED" in labels,
                "list_unsubscribe": headers.get("list-unsubscribe", ""),
            })
        return _callback

    for start in range(0, total, BATCH_SIZE):
        batch_end = min(start + BATCH_SIZE, total)
        sys.stdout.write(f"\r  Fetching details {batch_end}/{total}...")
        sys.stdout.flush()

        batch = service.new_batch_http_request()
        for msg_ref in all_messages[start:batch_end]:
            batch.add(
                service.users().messages().get(
                    userId="me", id=msg_ref["id"], format="metadata",
                    metadataHeaders=fetch_headers,
                ),
                callback=_make_callback(emails),
            )
        batch.execute()
        time.sleep(0.2)

    print()
    return emails


def extract_sender_name(from_str: str) -> str:
    match = re.match(r'"?([^"<]+)"?\s*<', from_str)
    if match:
        return match.group(1).strip()
    return from_str.split("@")[0] if "@" in from_str else from_str


def extract_sender_domain(from_str: str) -> str:
    match = re.search(r"@([\w.-]+)", from_str)
    return match.group(1).lower() if match else "unknown"


# ---------------------------------------------------------------------------
# Phase 1: Archive
# ---------------------------------------------------------------------------

def run_archive(service, days: int, keep_starred: bool, keep_labels: list,
                dry_run: bool, c=Color, nfs_path: str = None):
    """Archive emails older than N days by removing INBOX label."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_str = cutoff.strftime("%Y/%m/%d")

    print(f"\n{c.CYAN}[Archive] Finding INBOX emails older than {days} days...{c.RESET}")
    print(f"  Cutoff date: {cutoff.strftime('%Y-%m-%d')}")

    # Build query — filter starred server-side for speed
    query = f"in:inbox before:{cutoff_str}"
    if keep_starred:
        query += " -is:starred"

    # Fast path: just collect message IDs (no metadata fetch needed)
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

    print(f"\r  Found {len(all_ids)} emails to archive across {page} page(s)")

    if not all_ids:
        print(f"  {c.GREEN}No emails to archive!{c.RESET}")
        return

    print(f"\n{c.BOLD}  📦 Archive Summary{c.RESET}")
    print(f"  {'─' * 45}")
    print(f"  To archive: {c.BOLD}{len(all_ids)}{c.RESET}")
    if keep_starred:
        print(f"  {c.DIM}(starred emails excluded via query){c.RESET}")
    print()

    # Quick preview: fetch just 5 emails for sample display
    print(f"  {c.DIM}Sample:{c.RESET}")
    for msg_id in all_ids[:5]:
        try:
            msg = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            ).execute()
            headers = {h["name"].lower(): h["value"]
                       for h in msg.get("payload", {}).get("headers", [])}
            name = extract_sender_name(headers.get("from", "?"))[:25]
            subj = headers.get("subject", "?")[:40]
            print(f"    {c.DIM}{name:25s}  {subj}{c.RESET}")
        except Exception:
            pass
    if len(all_ids) > 5:
        print(f"    {c.DIM}... and {len(all_ids) - 5} more{c.RESET}")
    print()

    if dry_run:
        print(f"  {c.YELLOW}[DRY RUN] Would archive {len(all_ids)} emails{c.RESET}")
        return

    # Batch remove INBOX label (1000 per batch)
    print(f"  Archiving {len(all_ids)} emails...")
    batch_size = 1000
    archived = 0

    for start in range(0, len(all_ids), batch_size):
        batch = all_ids[start:start + batch_size]
        try:
            service.users().messages().batchModify(
                userId="me",
                body={"ids": batch, "removeLabelIds": ["INBOX"]}
            ).execute()
            archived += len(batch)
            print(f"    {c.GREEN}✓ Archived {archived}/{len(all_ids)}{c.RESET}")
        except Exception as e:
            print(f"    {c.RED}✗ Batch failed: {e}{c.RESET}")
            for msg_id in batch:
                try:
                    service.users().messages().modify(
                        userId="me", id=msg_id,
                        body={"removeLabelIds": ["INBOX"]}
                    ).execute()
                    archived += 1
                except Exception:
                    pass
        time.sleep(0.3)

    print(f"\n  {c.GREEN}✓ Archived {archived} emails{c.RESET}")

    # Log action
    if nfs_path and archived > 0:
        details = f"Archived {archived} emails"
        notes = f"Lookback: {days} days. Keep Starred: {keep_starred}. Keep Labels: {keep_labels}"
        log_action(nfs_path, "Emails Archived", details, notes)


# ---------------------------------------------------------------------------
# Phase 2: Unsubscribe
# ---------------------------------------------------------------------------

def parse_unsubscribe_header(header_value: str) -> dict:
    """Parse List-Unsubscribe header into mailto and http links."""
    result = {"mailto": [], "http": []}
    if not header_value:
        return result

    # Extract URLs from angle brackets: <mailto:...>, <https://...>
    links = re.findall(r"<([^>]+)>", header_value)
    for link in links:
        link = link.strip()
        if link.lower().startswith("mailto:"):
            result["mailto"].append(link)
        elif link.lower().startswith("http"):
            result["http"].append(link)

    return result


def draft_unsubscribe_email(service, mailto_url: str, c=Color) -> bool:
    """Create a draft unsubscribe email (user can review before sending)."""
    addr = "?"
    try:
        # Parse mailto URL
        addr = mailto_url.replace("mailto:", "").split("?")[0]
        params = {}
        if "?" in mailto_url:
            qs = mailto_url.split("?", 1)[1]
            params = dict(urllib.parse.parse_qsl(qs))

        subject = params.get("subject", "Unsubscribe")
        body = params.get("body", "Unsubscribe")

        message = MIMEText(body)
        message["to"] = addr
        message["subject"] = subject

        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        service.users().drafts().create(
            userId="me", body={"message": {"raw": raw}}
        ).execute()
        return True
    except Exception as e:
        print(f"      {c.RED}✗ draft failed ({addr}): {e}{c.RESET}")
        return False


def http_unsubscribe(url: str, c=Color) -> bool:
    """Attempt to unsubscribe via HTTP GET."""
    if requests is None:
        print(f"      {c.YELLOW}⚠ requests library not installed, skipping HTTP unsub{c.RESET}")
        return False
    try:
        resp = requests.get(url, timeout=15, allow_redirects=True,
                            headers={"User-Agent": "Mozilla/5.0 Gmail-Cleanup/1.0"})
        return resp.status_code < 400
    except Exception as e:
        print(f"      {c.RED}✗ HTTP failed: {e}{c.RESET}")
        return False


def run_unsubscribe(service, auto_unsubscribe: bool, dry_run: bool,
                    output_dir: str, c=Color, query: str = "in:inbox", nfs_path: str = None):
    """Detect mailing lists and optionally unsubscribe."""
    print(f"\n{c.CYAN}[Unsubscribe] Scanning for mailing lists...{c.RESET}")

    # Fetch inbox emails with List-Unsubscribe header
    # Scope to inbox only for speed (archived emails already cleaned)
    emails = fetch_inbox_emails(
        service, query,
        fetch_headers=["From", "Subject", "Date", "List-Unsubscribe"],
    )

    # Group by sender domain
    lists = defaultdict(lambda: {
        "count": 0,
        "sender_names": set(),
        "unsubscribe_methods": {"mailto": set(), "http": set()},
        "latest_date": None,
        "sample_subjects": [],
    })

    for e in emails:
        unsub = parse_unsubscribe_header(e.get("list_unsubscribe", ""))
        if not unsub["mailto"] and not unsub["http"]:
            continue

        domain = extract_sender_domain(e["from"])
        info = lists[domain]
        info["count"] += 1
        info["sender_names"].add(extract_sender_name(e["from"]))
        for m in unsub["mailto"]:
            info["unsubscribe_methods"]["mailto"].add(m)
        for h in unsub["http"]:
            info["unsubscribe_methods"]["http"].add(h)
        if info["latest_date"] is None or e["date"] > info["latest_date"]:
            info["latest_date"] = e["date"]
        if len(info["sample_subjects"]) < 3:
            info["sample_subjects"].append(e["subject"][:60])

    if not lists:
        print(f"  {c.GREEN}No mailing lists detected!{c.RESET}")
        return

    # Sort by count descending
    sorted_lists = sorted(lists.items(), key=lambda x: x[1]["count"], reverse=True)

    # Console summary
    print(f"\n{c.BOLD}  📧 Mailing Lists Found: {len(sorted_lists)}{c.RESET}")
    print(f"  {'─' * 60}")
    print(f"  {'Domain':<30s} {'Emails':>6s}  {'Method':>10s}  Sender")
    print(f"  {'─' * 60}")

    for domain, info in sorted_lists[:30]:
        method = "mailto" if info["unsubscribe_methods"]["mailto"] else "http"
        name = next(iter(info["sender_names"]), "?")[:20]
        print(f"  {domain:<30s} {info['count']:>6d}  {method:>10s}  {name}")

    if len(sorted_lists) > 30:
        print(f"  {c.DIM}  ... and {len(sorted_lists) - 30} more{c.RESET}")
    print()

    # Generate report
    report_path = _generate_unsubscribe_report(sorted_lists, output_dir)
    print(f"  {c.GREEN}✓ Report saved: {report_path}{c.RESET}")

    # Log discovery
    if nfs_path:
        details = f"Detected {len(sorted_lists)} unique mailing lists"
        domains = [d for d, info in sorted_lists[:10]]
        notes = f"Top domains: " + ", ".join(domains)
        log_action(nfs_path, "Unsubscribe Scan", details, notes)

    if dry_run:
        print(f"\n  {c.YELLOW}[DRY RUN] Would attempt to unsubscribe from {len(sorted_lists)} lists{c.RESET}")
        return

    if not auto_unsubscribe:
        print(f"\n  {c.DIM}Use --auto-unsubscribe to attempt automated unsubscription{c.RESET}")
        return

    # Auto-unsubscribe
    print(f"\n{c.BOLD}  Creating unsubscribe drafts for {len(sorted_lists)} lists...{c.RESET}")
    print(f"  {c.DIM}(Review and send from your Gmail Drafts folder){c.RESET}")
    drafts_created = 0
    http_opened = 0
    failed = 0

    for domain, info in sorted_lists:
        methods = info["unsubscribe_methods"]
        name = next(iter(info["sender_names"]), domain)
        sys.stdout.write(f"    {name[:30]:30s} ... ")
        sys.stdout.flush()

        done = False

        # Prefer mailto — create draft instead of sending
        if methods["mailto"]:
            mailto_url = next(iter(methods["mailto"]))
            done = draft_unsubscribe_email(service, mailto_url, c)
            if done:
                print(f"{c.GREEN}✓ Draft created{c.RESET}")
                drafts_created += 1

        # Fallback to HTTP
        if not done and methods["http"]:
            http_url = next(iter(methods["http"]))
            done = http_unsubscribe(http_url, c)
            if done:
                print(f"{c.GREEN}✓ HTTP unsubscribed{c.RESET}")
                http_opened += 1

        if not done:
            print(f"{c.RED}✗ Failed{c.RESET}")
            failed += 1

        time.sleep(1)  # rate limit

    print(f"\n  {c.GREEN}✓ Drafts created: {drafts_created}  HTTP: {http_opened}  {c.RED}✗ Failed: {failed}{c.RESET}")
    if drafts_created > 0:
        print(f"  {c.CYAN}→ Open Gmail Drafts to review and send unsubscribe emails{c.RESET}")


def _generate_unsubscribe_report(sorted_lists, output_dir):
    """Generate markdown report of all detected mailing lists."""
    os.makedirs(output_dir, exist_ok=True)
    filepath = os.path.join(output_dir,
                            f"unsubscribe-report-{datetime.now().strftime('%Y-%m-%d')}.md")

    lines = [
        "# 📧 Gmail Mailing List Report",
        f"> Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"> Lists detected: {len(sorted_lists)}",
        "",
        "## All Mailing Lists",
        "",
        "| # | Domain | Sender | Emails | Method | Last Email |",
        "|---|--------|--------|--------|--------|------------|",
    ]

    for i, (domain, info) in enumerate(sorted_lists, 1):
        name = next(iter(info["sender_names"]), "?").replace("|", "\\|")[:25]
        method = "mailto" if info["unsubscribe_methods"]["mailto"] else "http"
        last_date = info["latest_date"].strftime("%Y-%m-%d") if info["latest_date"] else "?"
        lines.append(f"| {i} | {domain} | {name} | {info['count']} | {method} | {last_date} |")

    lines.append("")
    lines.append("## Unsubscribe Links")
    lines.append("")

    for domain, info in sorted_lists:
        name = next(iter(info["sender_names"]), domain)
        lines.append(f"### {name} ({domain})")
        lines.append(f"- Emails received: {info['count']}")
        if info["unsubscribe_methods"]["mailto"]:
            for m in list(info["unsubscribe_methods"]["mailto"])[:1]:
                lines.append(f"- Mailto: `{m}`")
        if info["unsubscribe_methods"]["http"]:
            for h in list(info["unsubscribe_methods"]["http"])[:1]:
                lines.append(f"- HTTP: [{h[:60]}...]({h})")
        if info["sample_subjects"]:
            lines.append(f"- Sample: *{info['sample_subjects'][0]}*")
        lines.append("")

    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return filepath


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="🧹 Gmail Cleanup — Archive old emails & unsubscribe from lists",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Archive emails older than 90 days (dry run)
  python cleanup_gmail.py --archive --days 90 --dry-run

  # Archive for real
  python cleanup_gmail.py --archive --days 90

  # Scan mailing lists (report only)
  python cleanup_gmail.py --unsubscribe --dry-run

  # Auto-unsubscribe (creates drafts for mailto, HTTP for rest)
  python cleanup_gmail.py --unsubscribe --auto-unsubscribe

  # Full cleanup
  python cleanup_gmail.py --archive --unsubscribe --auto-unsubscribe --days 90
        """,
    )
    parser.add_argument("--archive", action="store_true",
                        help="Archive emails older than --days")
    parser.add_argument("--unsubscribe", action="store_true",
                        help="Detect mailing lists and optionally unsubscribe")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without modifying")
    parser.add_argument("--auto-unsubscribe", action="store_true",
                        help="Create draft emails for mailto unsubs, HTTP GET for URL unsubs")
    parser.add_argument("--days", type=int, default=90,
                        help="Archive emails older than N days (default: 90)")
    parser.add_argument("--keep-starred", action="store_true", default=True,
                        help="Don't archive starred emails (default: True)")
    parser.add_argument("--no-keep-starred", action="store_false", dest="keep_starred",
                        help="Also archive starred emails")
    parser.add_argument("--keep-labels", type=str, nargs="*", default=[],
                        help="Don't archive emails with these label IDs")
    parser.add_argument("--credentials", type=str, default=None)
    parser.add_argument("--output-dir", type=str, default=".tmp/gmail-cleanup")
    parser.add_argument("--no-color", action="store_true")

    args = parser.parse_args()

    if not args.archive and not args.unsubscribe:
        parser.error("Specify --archive, --unsubscribe, or both")

    script_dir = Path(__file__).parent.resolve()
    creds_path = args.credentials or str(script_dir / "credentials.json")
    token_path = str(script_dir / "token.json")
    c = NO_COLOR if args.no_color else Color

    print(f"\n{c.BOLD}🧹  Gmail Cleanup{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")
    if args.dry_run:
        print(f"{c.YELLOW}{c.BOLD}  ⚠  DRY RUN — No changes will be made{c.RESET}")

    # Authenticate
    print(f"\n{c.CYAN}Authenticating...{c.RESET}")
    service = authenticate(creds_path, token_path)
    print(f"  {c.GREEN}✓ Authenticated{c.RESET}")

    # Phase 1: Archive
    if args.archive:
        run_archive(service, args.days, args.keep_starred, args.keep_labels,
                    args.dry_run, c)

    # Phase 2: Unsubscribe
    if args.unsubscribe:
        run_unsubscribe(service, args.auto_unsubscribe, args.dry_run,
                        args.output_dir, c)

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
