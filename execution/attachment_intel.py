#!/usr/bin/env python3
"""
Attachment Intelligence System
-------------------------------
Catalogs email attachments, extracts text from documents (PDF, DOCX, XLSX),
detects emails with missing attachments, and tracks document exchange per contact.

Usage:
    python execution/attachment_intel.py --scan --days 30
    python execution/attachment_intel.py --scan --extract --days 14
    python execution/attachment_intel.py --missing-check --hours 24
    python execution/attachment_intel.py --contact-docs user@example.com
    python execution/attachment_intel.py --report
"""

import argparse
import base64
import io
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

from execution.gmail_utils import (
    authenticate,
    parse_email_address,
    extract_sender_name,
    Color,
    NO_COLOR,
    load_env_key,
    get_default_paths,
    load_json,
    atomic_json_write,
)
from execution.data_stores import load_contacts


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ATTACHMENT_KEYWORDS = [
    "attached",
    "attachment",
    "enclosed",
    "find attached",
    "see attached",
    "attaching",
]

URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)

MAX_EXTRACT_PER_RUN = 50
EXTRACT_TEXT_LIMIT = 2000
DOWNLOAD_DELAY = 0.1


# ---------------------------------------------------------------------------
# Core Functions
# ---------------------------------------------------------------------------

def _get_header(headers: list, name: str) -> str:
    """Get a header value by name from a list of Gmail header dicts."""
    name_lower = name.lower()
    for h in headers:
        if h["name"].lower() == name_lower:
            return h["value"]
    return ""


def _collect_attachments_from_parts(parts: list) -> list:
    """Recursively collect attachment metadata from message payload parts."""
    attachments = []
    for part in parts:
        filename = part.get("filename", "")
        if filename:
            body = part.get("body", {})
            attachments.append({
                "filename": filename,
                "mime_type": part.get("mimeType", "application/octet-stream"),
                "size_bytes": body.get("size", 0),
                "attachment_id": body.get("attachmentId", ""),
            })
        # Recurse into nested multipart structures
        nested = part.get("parts", [])
        if nested:
            attachments.extend(_collect_attachments_from_parts(nested))
    return attachments


def scan_attachments(service, days: int, nfs_path: str, c) -> list:
    """Scan emails with attachments and build a catalog.

    Args:
        service: Gmail API service object.
        days: Number of days to scan.
        nfs_path: NFS path for data storage (or None for local .tmp/).
        c: Color object for console output.

    Returns:
        List of catalog entry dicts.
    """
    query = f"has:attachment newer_than:{days}d"
    print(f"\n{c.BOLD}Scanning attachments{c.RESET} (query: {query})")

    # Step 1: Collect all message IDs with pagination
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

    print(f"\r  Found {len(all_ids)} email(s) with attachments across {page} page(s)")

    if not all_ids:
        print(f"  {c.DIM}No emails with attachments found.{c.RESET}")
        return []

    # Step 2: Fetch metadata for each message and extract attachment info
    catalog = []
    total = len(all_ids)
    BATCH_SIZE = 100

    def _make_callback(cat_list):
        def _callback(request_id, response, exception):
            if exception:
                return
            msg_id = response.get("id", "")
            thread_id = response.get("threadId", "")
            payload = response.get("payload", {})
            headers = payload.get("headers", [])

            sender_raw = _get_header(headers, "From")
            subject = _get_header(headers, "Subject") or "(no subject)"
            date_str = _get_header(headers, "Date")
            sender_name, sender_email = parse_email_address(sender_raw)

            # Collect attachments from parts
            parts = payload.get("parts", [])
            attachments = _collect_attachments_from_parts(parts)

            # Also check top-level payload (non-multipart messages with attachment)
            top_filename = payload.get("filename", "")
            if top_filename:
                body = payload.get("body", {})
                attachments.append({
                    "filename": top_filename,
                    "mime_type": payload.get("mimeType", "application/octet-stream"),
                    "size_bytes": body.get("size", 0),
                    "attachment_id": body.get("attachmentId", ""),
                })

            for att in attachments:
                cat_list.append({
                    "email_id": msg_id,
                    "thread_id": thread_id,
                    "filename": att["filename"],
                    "mime_type": att["mime_type"],
                    "size_bytes": att["size_bytes"],
                    "sender": sender_name or extract_sender_name(sender_raw),
                    "sender_email": sender_email,
                    "subject": subject,
                    "date": date_str,
                    "attachment_id": att["attachment_id"],
                    "extracted_text": None,
                })
        return _callback

    for start in range(0, total, BATCH_SIZE):
        batch_end = min(start + BATCH_SIZE, total)
        sys.stdout.write(f"\r  Fetching metadata {batch_end}/{total}...")
        sys.stdout.flush()

        batch = service.new_batch_http_request()
        for msg_id in all_ids[start:batch_end]:
            batch.add(
                service.users().messages().get(
                    userId="me",
                    id=msg_id,
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Date"],
                ),
                callback=_make_callback(catalog),
            )
        batch.execute()
        time.sleep(0.2)

    print(f"\r  Cataloged {len(catalog)} attachment(s) from {total} email(s)          ")

    # Save catalog
    output_dir = _resolve_output_dir(nfs_path)
    catalog_path = os.path.join(output_dir, "attachments_catalog.json")
    atomic_json_write(catalog_path, {
        "schema_version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "scan_days": days,
        "total_emails": total,
        "total_attachments": len(catalog),
        "catalog": catalog,
    })
    print(f"  Saved catalog to {catalog_path}")

    return catalog


def extract_attachment_text(service, attachment: dict, nfs_path: str, c) -> str:
    """Download an attachment and extract text content.

    Supports PDF (via PyPDF2), DOCX (via python-docx), and XLSX (via openpyxl).

    Args:
        service: Gmail API service object.
        attachment: A single catalog entry dict.
        nfs_path: NFS path for data storage.
        c: Color object.

    Returns:
        Extracted text (first 2000 chars), or None if extraction failed.
    """
    email_id = attachment.get("email_id", "")
    attachment_id = attachment.get("attachment_id", "")
    filename = attachment.get("filename", "")
    mime_type = attachment.get("mime_type", "").lower()

    if not attachment_id:
        return None

    # Determine if this is an extractable type
    is_pdf = mime_type == "application/pdf" or filename.lower().endswith(".pdf")
    is_docx = (
        mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or filename.lower().endswith(".docx")
    )
    is_xlsx = (
        mime_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        or filename.lower().endswith(".xlsx")
    )

    if not (is_pdf or is_docx or is_xlsx):
        return None

    # Download the attachment
    try:
        att_data = (
            service.users()
            .messages()
            .attachments()
            .get(userId="me", messageId=email_id, id=attachment_id)
            .execute()
        )
    except Exception as e:
        print(f"    {c.RED}Download failed for {filename}: {e}{c.RESET}")
        return None

    raw_data = att_data.get("data", "")
    if not raw_data:
        return None

    file_bytes = base64.urlsafe_b64decode(raw_data)
    extracted = None

    # --- PDF extraction ---
    if is_pdf:
        try:
            import PyPDF2
        except ImportError:
            print(f"    {c.DIM}PyPDF2 not installed, skipping PDF: {filename}{c.RESET}")
            return None

        try:
            reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
            text_parts = []
            for page in reader.pages:
                page_text = page.extract_text()
                if page_text:
                    text_parts.append(page_text)
            extracted = "\n".join(text_parts)
        except Exception as e:
            print(f"    {c.RED}PDF parse error for {filename}: {e}{c.RESET}")
            return None

    # --- DOCX extraction ---
    elif is_docx:
        try:
            import docx
        except ImportError:
            print(f"    {c.DIM}python-docx not installed, skipping DOCX: {filename}{c.RESET}")
            return None

        try:
            doc = docx.Document(io.BytesIO(file_bytes))
            text_parts = [p.text for p in doc.paragraphs if p.text.strip()]
            extracted = "\n".join(text_parts)
        except Exception as e:
            print(f"    {c.RED}DOCX parse error for {filename}: {e}{c.RESET}")
            return None

    # --- XLSX extraction ---
    elif is_xlsx:
        try:
            import openpyxl
        except ImportError:
            print(f"    {c.DIM}openpyxl not installed, skipping XLSX: {filename}{c.RESET}")
            return None

        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
            text_parts = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                text_parts.append(f"[Sheet: {sheet_name}]")
                row_count = 0
                for row in ws.iter_rows(values_only=True):
                    cells = [str(cell) if cell is not None else "" for cell in row]
                    text_parts.append(" | ".join(cells))
                    row_count += 1
                    if row_count >= 20:  # First 20 rows per sheet
                        text_parts.append("... (truncated)")
                        break
            wb.close()
            extracted = "\n".join(text_parts)
        except Exception as e:
            print(f"    {c.RED}XLSX parse error for {filename}: {e}{c.RESET}")
            return None

    if extracted:
        return extracted[:EXTRACT_TEXT_LIMIT]
    return None


def check_missing_attachments(service, hours: int, c) -> list:
    """Detect emails that mention attachments but have none.

    Args:
        service: Gmail API service object.
        hours: Number of hours to scan.
        c: Color object.

    Returns:
        List of dicts with email_id, subject, sender, snippet for suspicious emails.
    """
    query = f"newer_than:{hours}h -has:attachment"
    print(f"\n{c.BOLD}Checking for missing attachments{c.RESET} (last {hours}h)")

    # Collect message IDs with pagination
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

    print(f"\r  Found {len(all_ids)} email(s) without attachments to check          ")

    if not all_ids:
        return []

    # Fetch full format to inspect body text
    suspicious = []
    total = len(all_ids)
    BATCH_SIZE = 50

    def _make_callback(suspect_list):
        def _callback(request_id, response, exception):
            if exception:
                return

            msg_id = response.get("id", "")
            payload = response.get("payload", {})
            headers = payload.get("headers", [])
            snippet = response.get("snippet", "")

            sender_raw = _get_header(headers, "From")
            subject = _get_header(headers, "Subject") or "(no subject)"
            date_str = _get_header(headers, "Date")

            # Extract body text for keyword check
            body_text = _extract_plain_text(payload).lower()
            combined_text = (body_text + " " + snippet.lower())

            # Check for attachment keywords
            has_keyword = any(kw in combined_text for kw in ATTACHMENT_KEYWORDS)
            if not has_keyword:
                return

            # Exclude emails that contain URLs (links often replace attachments)
            if URL_PATTERN.search(body_text):
                return

            sender_name, sender_email = parse_email_address(sender_raw)
            suspect_list.append({
                "email_id": msg_id,
                "subject": subject,
                "sender": sender_name or extract_sender_name(sender_raw),
                "sender_email": sender_email,
                "date": date_str,
                "snippet": snippet[:200],
            })
        return _callback

    for start in range(0, total, BATCH_SIZE):
        batch_end = min(start + BATCH_SIZE, total)
        sys.stdout.write(f"\r  Analyzing {batch_end}/{total}...")
        sys.stdout.flush()

        batch = service.new_batch_http_request()
        for msg_id in all_ids[start:batch_end]:
            batch.add(
                service.users().messages().get(
                    userId="me", id=msg_id, format="full"
                ),
                callback=_make_callback(suspicious),
            )
        batch.execute()
        time.sleep(0.2)

    print(f"\r  Found {len(suspicious)} email(s) possibly missing attachments          ")
    return suspicious


def _extract_plain_text(payload: dict) -> str:
    """Extract plain text from a Gmail payload (simplified, for keyword search)."""
    mime_type = payload.get("mimeType", "")

    if mime_type == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            try:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                pass
        return ""

    if mime_type == "text/html" and payload.get("body", {}).get("data"):
        raw = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
        text = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"\s+", " ", text).strip()

    parts = payload.get("parts", [])
    for part in parts:
        result = _extract_plain_text(part)
        if result:
            return result

    return ""


def get_contact_documents(catalog: list, contact_email: str) -> list:
    """Filter catalog to show documents exchanged with a specific contact.

    Args:
        catalog: List of catalog entry dicts.
        contact_email: Email address to filter by.

    Returns:
        List of matching catalog entries, sorted by date (most recent first).
    """
    contact_email = contact_email.lower()
    matches = [
        entry for entry in catalog
        if entry.get("sender_email", "").lower() == contact_email
    ]

    # Sort by date descending (most recent first)
    def _sort_key(entry):
        try:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(entry.get("date", ""))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    matches.sort(key=_sort_key, reverse=True)

    # Group by direction
    grouped = {
        "received_from": matches,
        "total_documents": len(matches),
        "total_size_bytes": sum(e.get("size_bytes", 0) for e in matches),
        "documents": matches,
    }
    return grouped


def generate_catalog_report(catalog: list, output_dir: str, c):
    """Print and save a summary report of all cataloged attachments.

    Args:
        catalog: List of catalog entry dicts.
        output_dir: Directory to save the report.
        c: Color object.
    """
    if not catalog:
        print(f"\n{c.YELLOW}No attachments in catalog to report on.{c.RESET}")
        return

    print(f"\n{c.BOLD}{'=' * 60}{c.RESET}")
    print(f"{c.BOLD}  ATTACHMENT INTELLIGENCE REPORT{c.RESET}")
    print(f"{c.BOLD}{'=' * 60}{c.RESET}")

    total_size = sum(e.get("size_bytes", 0) for e in catalog)

    # --- Summary ---
    print(f"\n{c.CYAN}Summary:{c.RESET}")
    print(f"  Total attachments: {len(catalog)}")
    print(f"  Total size:        {_format_size(total_size)}")
    print(f"  Unique senders:    {len(set(e.get('sender_email', '') for e in catalog))}")

    # --- Group by MIME type ---
    by_mime = defaultdict(list)
    for entry in catalog:
        by_mime[entry.get("mime_type", "unknown")].append(entry)

    print(f"\n{c.CYAN}By File Type:{c.RESET}")
    for mime_type in sorted(by_mime.keys(), key=lambda m: -len(by_mime[m])):
        entries = by_mime[mime_type]
        size = sum(e.get("size_bytes", 0) for e in entries)
        print(f"  {mime_type:<55} {len(entries):>4} files  {_format_size(size):>10}")

    # --- Group by sender ---
    by_sender = defaultdict(list)
    for entry in catalog:
        key = entry.get("sender_email", "unknown")
        by_sender[key].append(entry)

    print(f"\n{c.CYAN}Top Senders (by attachment count):{c.RESET}")
    top_senders = sorted(by_sender.items(), key=lambda x: -len(x[1]))[:15]
    for sender_email, entries in top_senders:
        sender_name = entries[0].get("sender", sender_email)
        size = sum(e.get("size_bytes", 0) for e in entries)
        print(f"  {sender_name:<35} {sender_email:<30} {len(entries):>4} files  {_format_size(size):>10}")

    # --- Recent attachments ---
    def _parse_date(entry):
        try:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(entry.get("date", ""))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    sorted_catalog = sorted(catalog, key=_parse_date, reverse=True)

    print(f"\n{c.CYAN}Recent Attachments (last 20):{c.RESET}")
    for entry in sorted_catalog[:20]:
        fname = entry.get("filename", "?")
        sender = entry.get("sender", "?")
        size = _format_size(entry.get("size_bytes", 0))
        date = entry.get("date", "?")
        extracted = " [text extracted]" if entry.get("extracted_text") else ""
        # Truncate long filenames
        if len(fname) > 40:
            fname = fname[:37] + "..."
        print(f"  {c.GREEN}{fname:<42}{c.RESET} {size:>10}  from {sender:<25} {c.DIM}{date}{c.RESET}{extracted}")

    # --- Save report ---
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_attachments": len(catalog),
        "total_size_bytes": total_size,
        "total_size_human": _format_size(total_size),
        "unique_senders": len(set(e.get("sender_email", "") for e in catalog)),
        "by_mime_type": {
            mt: {"count": len(entries), "size_bytes": sum(e.get("size_bytes", 0) for e in entries)}
            for mt, entries in by_mime.items()
        },
        "top_senders": [
            {
                "email": email,
                "name": entries[0].get("sender", email),
                "count": len(entries),
                "size_bytes": sum(e.get("size_bytes", 0) for e in entries),
            }
            for email, entries in top_senders
        ],
    }

    os.makedirs(output_dir, exist_ok=True)
    report_path = os.path.join(output_dir, "attachment_report.json")
    atomic_json_write(report_path, report)
    print(f"\n  Report saved to {report_path}")

    print(f"\n{c.BOLD}{'=' * 60}{c.RESET}\n")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _format_size(size_bytes: int) -> str:
    """Format byte count as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"


def _resolve_output_dir(nfs_path: str = None) -> str:
    """Resolve the output directory for attachment data."""
    if nfs_path:
        d = os.path.join(nfs_path, "attachments")
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = os.path.join(root, ".tmp", "attachments")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Attachment Intelligence System — catalog, extract, and analyze email attachments.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  python execution/attachment_intel.py --scan --days 30
  python execution/attachment_intel.py --scan --extract --days 14
  python execution/attachment_intel.py --missing-check --hours 24
  python execution/attachment_intel.py --contact-docs user@example.com
  python execution/attachment_intel.py --report
""",
    )

    parser.add_argument("--scan", action="store_true", help="Scan and catalog attachments")
    parser.add_argument("--days", type=int, default=30, help="Days to scan (default: 30)")
    parser.add_argument("--extract", action="store_true", help="Also extract text from PDFs/DOCX/XLSX")
    parser.add_argument("--missing-check", action="store_true", help="Check for missing attachments")
    parser.add_argument("--hours", type=int, default=24, help="Hours for missing check (default: 24)")
    parser.add_argument("--contact-docs", type=str, metavar="EMAIL", help="Show documents for a specific contact")
    parser.add_argument("--report", action="store_true", help="Print catalog report")
    parser.add_argument("--output-dir", type=str, default=None, help="Output directory (default: .tmp/attachments)")
    parser.add_argument("--credentials", type=str, default=None, help="Path to credentials.json")
    parser.add_argument("--nfs-path", type=str, default=None, help="NFS path for data storage")
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")

    args = parser.parse_args()

    # Resolve color
    c = NO_COLOR if args.no_color else Color

    # Resolve output directory
    if args.output_dir:
        output_dir = args.output_dir
    else:
        output_dir = _resolve_output_dir(args.nfs_path)

    nfs_path = args.nfs_path

    # Check if any action was requested
    if not (args.scan or args.missing_check or args.contact_docs or args.report):
        parser.print_help()
        sys.exit(1)

    # Authenticate if we need the Gmail API
    service = None
    if args.scan or args.missing_check:
        default_creds, default_token = get_default_paths()
        credentials_path = args.credentials or default_creds
        token_path = os.path.join(os.path.dirname(credentials_path), "token.json")

        print(f"{c.BOLD}Authenticating with Gmail API...{c.RESET}")
        service = authenticate(credentials_path, token_path)

    # --- Scan ---
    if args.scan:
        catalog = scan_attachments(service, args.days, nfs_path, c)

        # --- Extract text ---
        if args.extract and catalog:
            extractable = [
                entry for entry in catalog
                if entry.get("attachment_id")
                and (
                    entry.get("mime_type", "").lower() in (
                        "application/pdf",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                    or entry.get("filename", "").lower().endswith((".pdf", ".docx", ".xlsx"))
                )
            ]

            if extractable:
                count = min(len(extractable), MAX_EXTRACT_PER_RUN)
                print(f"\n{c.BOLD}Extracting text{c.RESET} from {count} of {len(extractable)} extractable attachment(s)")

                extracted_count = 0
                for i, entry in enumerate(extractable[:count]):
                    sys.stdout.write(f"\r  Processing {i + 1}/{count}: {entry['filename'][:50]:<50}")
                    sys.stdout.flush()

                    text = extract_attachment_text(service, entry, nfs_path, c)
                    if text:
                        entry["extracted_text"] = text
                        extracted_count += 1

                    time.sleep(DOWNLOAD_DELAY)

                print(f"\r  Extracted text from {extracted_count}/{count} attachment(s)                              ")

                # Re-save catalog with extracted text
                catalog_path = os.path.join(output_dir, "attachments_catalog.json")
                atomic_json_write(catalog_path, {
                    "schema_version": 1,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "scan_days": args.days,
                    "total_attachments": len(catalog),
                    "catalog": catalog,
                })
                print(f"  Updated catalog saved to {catalog_path}")
            else:
                print(f"\n  {c.DIM}No extractable attachments (PDF/DOCX/XLSX) found.{c.RESET}")

    # --- Missing Attachment Check ---
    if args.missing_check:
        suspicious = check_missing_attachments(service, args.hours, c)
        if suspicious:
            print(f"\n{c.YELLOW}{c.BOLD}Possibly Missing Attachments:{c.RESET}")
            for entry in suspicious:
                print(f"  {c.YELLOW}!{c.RESET} {entry['subject']}")
                print(f"    From: {entry['sender']} <{entry['sender_email']}>")
                print(f"    Date: {entry['date']}")
                print(f"    Snippet: {c.DIM}{entry['snippet']}{c.RESET}")
                print()

            # Save results
            missing_path = os.path.join(output_dir, "missing_attachments.json")
            atomic_json_write(missing_path, {
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "hours_checked": args.hours,
                "suspicious_emails": suspicious,
            })
            print(f"  Results saved to {missing_path}")
        else:
            print(f"\n  {c.GREEN}No missing attachments detected.{c.RESET}")

    # --- Contact Documents ---
    if args.contact_docs:
        # Load existing catalog
        catalog_path = os.path.join(output_dir, "attachments_catalog.json")
        catalog_data = load_json(catalog_path, {"catalog": []})
        catalog = catalog_data.get("catalog", [])

        if not catalog:
            print(f"\n{c.YELLOW}No catalog found. Run --scan first.{c.RESET}")
            sys.exit(1)

        result = get_contact_documents(catalog, args.contact_docs)
        docs = result.get("documents", [])

        print(f"\n{c.BOLD}Documents from {args.contact_docs}:{c.RESET}")
        print(f"  Total documents: {result['total_documents']}")
        print(f"  Total size:      {_format_size(result['total_size_bytes'])}")

        if docs:
            print()
            for entry in docs:
                fname = entry.get("filename", "?")
                size = _format_size(entry.get("size_bytes", 0))
                subject = entry.get("subject", "?")
                date = entry.get("date", "?")
                extracted = " [text extracted]" if entry.get("extracted_text") else ""
                print(f"  {c.GREEN}{fname}{c.RESET}")
                print(f"    Size: {size}  Subject: {subject}")
                print(f"    Date: {c.DIM}{date}{c.RESET}{extracted}")
                print()
        else:
            print(f"\n  {c.DIM}No documents found from this contact.{c.RESET}")

        # Also check contacts store for enrichment
        contacts_data = load_contacts(nfs_path)
        contact_profile = contacts_data.get("contacts", {}).get(args.contact_docs.lower(), {})
        if contact_profile:
            name = contact_profile.get("name", "")
            if name:
                print(f"  {c.CYAN}Contact name: {name}{c.RESET}")

    # --- Report ---
    if args.report:
        catalog_path = os.path.join(output_dir, "attachments_catalog.json")
        catalog_data = load_json(catalog_path, {"catalog": []})
        catalog = catalog_data.get("catalog", [])

        if not catalog:
            print(f"\n{c.YELLOW}No catalog found. Run --scan first.{c.RESET}")
            sys.exit(1)

        generate_catalog_report(catalog, output_dir, c)


if __name__ == "__main__":
    main()
