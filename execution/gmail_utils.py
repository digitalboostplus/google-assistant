#!/usr/bin/env python3
"""
Gmail Shared Utilities
----------------------
Common functions extracted from across all execution scripts.
Provides: authentication, email parsing, body extraction, batch fetching,
console colors, atomic JSON writes, and sender parsing.
"""

import base64
import html
import json
import os
import re
import sys
import tempfile
import time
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
# Console Colors
# ---------------------------------------------------------------------------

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
# Authentication
# ---------------------------------------------------------------------------

def authenticate(credentials_path: str, token_path: str, scopes: list = None) -> object:
    """Authenticate with Gmail API via OAuth2.

    Works with any scope set. Handles token refresh, expired tokens,
    and first-time browser-based consent flow.
    """
    if scopes is None:
        scopes = ["https://www.googleapis.com/auth/gmail.modify"]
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
                print("  4. Go to Credentials -> Create Credentials -> OAuth 2.0 Client ID")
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


def get_default_paths():
    """Return default credentials and token paths relative to execution/ dir."""
    script_dir = Path(__file__).parent.resolve()
    return str(script_dir / "credentials.json"), str(script_dir / "token.json")


def load_env_key(key: str, env_path: str = None) -> str:
    """Load an environment variable, falling back to .env file."""
    val = os.environ.get(key, "")
    if val:
        return val

    if env_path is None:
        env_path = str(Path(__file__).parent.parent / ".env")

    if os.path.exists(env_path):
        with open(env_path, "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    val = line.split("=", 1)[1].strip().strip("'\"")
                    os.environ[key] = val
                    return val
    return ""


# ---------------------------------------------------------------------------
# Email Parsing
# ---------------------------------------------------------------------------

def parse_email_address(from_header: str) -> tuple:
    """Extract (name, email) from a From header like 'Name <email@domain.com>'."""
    match = re.search(r"<(.+?)>", from_header)
    if match:
        email = match.group(1).lower()
        name = from_header[:match.start()].strip().strip('"')
    else:
        email = from_header.strip().lower()
        name = ""
    return name, email


def extract_sender_name(from_str: str) -> str:
    """Extract readable name from 'Name <email>' format."""
    match = re.match(r'"?([^"<]+)"?\s*<', from_str)
    if match:
        return match.group(1).strip()
    return from_str.split("@")[0] if "@" in from_str else from_str


def extract_sender_domain(from_str: str) -> str:
    """Extract domain from sender email address."""
    match = re.search(r"@([\w.-]+)", from_str)
    return match.group(1).lower() if match else "unknown"


def extract_body(payload: dict) -> str:
    """Recursively extract plain text body from a Gmail API message payload.

    Prefers text/plain, falls back to text/html with tag stripping.
    Handles nested multipart structures.
    """
    mime_type = payload.get("mimeType", "")

    # Direct text/plain body
    if mime_type == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            try:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                pass
        return ""

    # Direct text/html body (fallback)
    if mime_type == "text/html" and payload.get("body", {}).get("data"):
        raw = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
        text = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"\s+", " ", text).strip()

    # Multipart — recurse through parts
    parts = payload.get("parts", [])

    # First pass: look for text/plain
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
            result = extract_body(part)
            if result:
                return result

    # Second pass: fall back to text/html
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


def parse_email(msg: dict, include_body: bool = True) -> dict:
    """Parse a Gmail API message (full or metadata format) into a clean dict.

    Works with both format='full' (includes body) and format='metadata'.
    """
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

    result = {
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
        "message_id": headers.get("message-id", ""),
        "references": headers.get("references", ""),
    }

    if include_body:
        result["body"] = extract_body(msg.get("payload", {}))

    return result


# ---------------------------------------------------------------------------
# Batch Email Fetching
# ---------------------------------------------------------------------------

def fetch_emails_batch(service, query: str, max_results: int = None,
                       fmt: str = "full", metadata_headers: list = None,
                       fields: list = None, c=None) -> list:
    """Generalized batch email fetcher with pagination + BatchHttpRequest.

    Args:
        service: Gmail API service object
        query: Gmail search query (e.g., "in:inbox newer_than:1d")
        max_results: Cap on total emails to fetch (None = unlimited)
        fmt: Gmail format - "full" (with body) or "metadata"
        metadata_headers: Headers to fetch in metadata mode
        fields: Not used yet, reserved for partial response
        c: Color object for output (None = no output)

    Returns:
        List of parsed email dicts
    """
    if c is None:
        c = NO_COLOR

    # Step 1: Collect all message IDs via pagination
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

        if max_results and len(all_ids) >= max_results:
            all_ids = all_ids[:max_results]
            break

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    print(f"\r  Found {len(all_ids)} message(s) across {page} page(s)")

    if not all_ids:
        return []

    # Step 2: Batch fetch details
    emails = []
    total = len(all_ids)
    BATCH_SIZE = 50 if fmt == "full" else 100
    include_body = fmt == "full"

    def _make_callback(email_list):
        def _callback(request_id, response, exception):
            if exception:
                return
            email_list.append(parse_email(response, include_body=include_body))
        return _callback

    for start in range(0, total, BATCH_SIZE):
        batch_end = min(start + BATCH_SIZE, total)
        sys.stdout.write(f"\r  Fetching details {batch_end}/{total}...")
        sys.stdout.flush()

        batch = service.new_batch_http_request()
        for msg_id in all_ids[start:batch_end]:
            get_kwargs = {"userId": "me", "id": msg_id, "format": fmt}
            if fmt == "metadata" and metadata_headers:
                get_kwargs["metadataHeaders"] = metadata_headers
            batch.add(
                service.users().messages().get(**get_kwargs),
                callback=_make_callback(emails),
            )
        batch.execute()
        time.sleep(0.2)

    print()
    return emails


# ---------------------------------------------------------------------------
# Atomic JSON Write
# ---------------------------------------------------------------------------

def atomic_json_write(path: str, data: dict):
    """Safely write JSON data to a file using write-to-temp + rename.

    This prevents partial writes from corrupting the file on NFS or
    if the process is interrupted.
    """
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)

    # Write to temp file in the same directory (for same-filesystem rename)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, default=str)
        # Atomic rename (same filesystem)
        if os.path.exists(path):
            os.replace(tmp_path, path)
        else:
            os.rename(tmp_path, path)
    except Exception:
        # Clean up temp file on failure
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def atomic_jsonl_append(path: str, entry: dict):
    """Append a single JSON line to a JSONL file."""
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def load_json(path: str, default=None):
    """Load JSON file, returning default if missing or corrupt."""
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


# ---------------------------------------------------------------------------
# Common Constants
# ---------------------------------------------------------------------------

NOREPLY_PATTERNS = [
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "notifications@",
    "alert@", "alerts@", "system@", "auto@",
]

SKIP_SENDERS = {
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "notifications", "notification", "mailer-daemon",
    "postmaster", "support", "info", "billing", "invoice",
    "newsletter", "marketing", "updates", "alert", "alerts",
}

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

SYSTEM_LABELS = {
    "INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "UNREAD",
    "IMPORTANT", "CHAT", "CATEGORY_PERSONAL", "CATEGORY_SOCIAL",
    "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
}


def is_automated_sender(from_header: str) -> bool:
    """Check if a sender is likely automated (no-reply, system, etc.)."""
    _, addr = parse_email_address(from_header)
    local_part = addr.split("@")[0] if "@" in addr else ""
    domain = addr.split("@")[1] if "@" in addr else ""

    if local_part in SKIP_SENDERS:
        return True
    if domain in SKIP_DOMAINS:
        return True
    if any(p in addr for p in NOREPLY_PATTERNS):
        return True
    return False


def get_user_email(service) -> str:
    """Get the authenticated user's email address."""
    try:
        profile = service.users().getProfile(userId="me").execute()
        return profile.get("emailAddress", "me")
    except Exception:
        return "me"
