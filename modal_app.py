import os
import modal
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Modal App Definition
# ---------------------------------------------------------------------------
# NOTE: All tasks are configured to be SAFE.
# - Cleanup only archives or scans.
# - Organizer only manages labels.
# - Auto-Drafter only creates Gmail Drafts.
# No emails are sent automatically in this configuration.
# ---------------------------------------------------------------------------

# Define the container image with all required dependencies
image = (
    modal.Image.debian_slim()
    .pip_install(
        "google-auth-oauthlib",
        "google-api-python-client",
        "google-generativeai",
        "requests",
        "PyPDF2",
        "python-docx",
        "openpyxl",
        "python-dateutil",
    )
    .add_local_python_source("execution")
)

app = modal.App("gmail-automation", image=image)

# Network File System for persistent data (Rules, Style DB, Reports, Intelligence)
nfs = modal.NetworkFileSystem.from_name("gmail-automation-data", create_if_missing=True)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def setup_credentials():
    """Write Gmail credentials and token from secrets to /tmp for scripts to use."""
    creds_json = os.environ.get("GMAIL_CREDENTIALS")
    token_json = os.environ.get("GMAIL_TOKEN")

    if not creds_json or not token_json:
        raise ValueError("GMAIL_CREDENTIALS or GMAIL_TOKEN secret not found in environment")

    creds_path = "/tmp/credentials.json"
    token_path = "/tmp/token.json"

    with open(creds_path, "w") as f:
        f.write(creds_json)
    with open(token_path, "w") as f:
        f.write(token_json)

    # Also write calendar token if available
    cal_token = os.environ.get("GMAIL_CALENDAR_TOKEN")
    if cal_token:
        with open("/tmp/token_calendar.json", "w") as f:
            f.write(cal_token)

    return creds_path, token_path


# ---------------------------------------------------------------------------
# Existing Scheduled Tasks (Original 4)
# ---------------------------------------------------------------------------

@app.function(
    schedule=modal.Cron("*/10 * * * *"),  # Every 10 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def organize_daily(dry_run: bool = False):
    """Run Gmail Organizer audit and application."""
    from execution.organize_gmail import (
        authenticate, fetch_all_emails, load_rules, email_matches_rule, run_organize
    )
    from collections import defaultdict

    print(f"[{datetime.now()}] Starting Gmail Organizer... (Dry Run: {dry_run})")
    creds_path, token_path = setup_credentials()
    service = authenticate(creds_path, token_path)

    # 10-min window
    query = "newer_than:10m"
    emails = fetch_all_emails(service, query=query)

    if not emails:
        print("No emails found in the last 10 minutes.")
        return

    # Load rules from NFS
    rules_path = "/data/rules.json"
    label_rules = load_rules(rules_path)

    # Match emails against rules
    rule_matches = defaultdict(list)
    for e in emails:
        for rule in label_rules:
            if email_matches_rule(e, rule):
                rule_matches[rule["label"]].append(e)
                break  # First match wins

    # Run Organize
    print(f"Applying labels to {len(emails)} emails (dry_run={dry_run})...")
    run_organize(service, emails, rule_matches, delete_unused=False, dry_run=dry_run, nfs_path="/data")
    print("Done.")

@app.function(
    schedule=modal.Cron("*/10 * * * *"),  # Every 10 minutes
    secrets=[modal.Secret.from_name("gmail-secrets")],
    network_file_systems={"/data": nfs},
)
def cleanup_daily(dry_run: bool = False):
    """Run Gmail Cleanup (Archive and Unsubscribe scan)."""
    from execution.cleanup_gmail import authenticate, run_archive, run_unsubscribe

    print(f"[{datetime.now()}] Starting Gmail Cleanup... (Dry Run: {dry_run})")
    creds_path, token_path = setup_credentials()
    service = authenticate(creds_path, token_path)

    # Archive emails > 90 days
    print(f"Archiving old emails (dry_run={dry_run})...")
    run_archive(service, days=90, keep_starred=True, keep_labels=[], dry_run=dry_run, nfs_path="/data")

    # Run Unsubscribe Scan (10-minute window)
    query = "in:inbox newer_than:10m"
    print(f"Scanning for mailing lists (dry_run={dry_run})...")
    run_unsubscribe(service, auto_unsubscribe=False, dry_run=dry_run, output_dir="/data/reports", query=query, nfs_path="/data")
    print("Done.")

@app.function(
    schedule=modal.Cron("*/10 * * * *"),  # Every 10 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def draft_responses_periodic(dry_run: bool = False):
    """Run AI Auto-Drafter to generate responses for review."""
    from execution.draft_responses import authenticate, run_drafter, load_style_db

    print(f"[{datetime.now()}] Starting AI Auto-Drafter... (Dry Run: {dry_run})")
    creds_path, token_path = setup_credentials()
    service = authenticate(creds_path, token_path)

    # Load style DB from NFS
    style_db_path = "/data/email_style_db.json"
    style_db = load_style_db(style_db_path)

    api_key = os.environ.get("GEMINI_API_KEY")

    # Generate drafts for last 10 minutes (UNREAD only)
    query = "in:inbox is:unread newer_than:10m -in:sent -in:draft"
    run_drafter(
        service, style_db,
        model_name="gemini-2.0-flash",
        api_key=api_key,
        dry_run=dry_run,
        output_dir="/data/reports",
        query=query,
        nfs_path="/data"
    )
    print("Done.")

@app.function(
    schedule=modal.Cron("0 14,23 * * *"),  # 8am and 5pm CST
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def daily_briefing_task():
    """Generate and draft a daily intelligence briefing."""
    from execution.daily_briefing import generate_briefing, send_briefing
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Generating Daily Briefing...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.compose",
              "https://www.googleapis.com/auth/gmail.modify"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    # Determine morning vs evening based on UTC hour
    hour = datetime.now(timezone.utc).hour
    briefing_type = "morning" if hour < 18 else "evening"

    briefing_body = generate_briefing("/data", api_key, "gemini-2.0-flash", briefing_type)
    if briefing_body:
        send_briefing(service, briefing_body, briefing_type)
        print(f"{briefing_type.title()} briefing sent to drafts.")
    else:
        print("Briefing generation skipped (no data).")


# ---------------------------------------------------------------------------
# New Scheduled Tasks (Phase 6)
# ---------------------------------------------------------------------------

@app.function(
    schedule=modal.Cron("*/10 * * * *"),  # Every 10 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def thread_analysis_periodic():
    """Analyze email thread states for conversation tracking."""
    from execution.thread_analyzer import analyze_threads
    from execution.gmail_utils import authenticate, get_user_email

    print(f"[{datetime.now()}] Starting Thread Analysis...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    analyze_threads(service, hours=1, api_key=api_key,
                    model_name="gemini-2.0-flash", nfs_path="/data")
    print("Done.")


@app.function(
    schedule=modal.Cron("0 */4 * * *"),  # Every 4 hours
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def followup_tracker_periodic():
    """Scan for overdue follow-ups and generate nudge drafts."""
    from execution.followup_tracker import run_followup_tracker
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Starting Follow-up Tracker...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.modify",
              "https://www.googleapis.com/auth/gmail.compose"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    run_followup_tracker(service, days=14, api_key=api_key,
                         model_name="gemini-2.0-flash",
                         nfs_path="/data", draft_nudges=True)
    print("Done.")


@app.function(
    schedule=modal.Cron("*/30 * * * *"),  # Every 30 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def check_draft_outcomes():
    """Learning engine: track draft outcomes and update sender scores."""
    from execution.learning_engine import check_draft_outcomes as _check, update_scores
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Checking Draft Outcomes...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.modify"]
    service = authenticate(creds_path, token_path, scopes)

    _check(service, nfs_path="/data")
    update_scores(service, nfs_path="/data")
    print("Done.")


@app.function(
    schedule=modal.Cron("0 */2 * * *"),  # Every 2 hours
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def deadline_check_periodic():
    """Check for approaching deadlines and create reminders."""
    from execution.proactive_assistant import check_deadlines, check_vip_activity
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Checking Deadlines...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.modify",
              "https://www.googleapis.com/auth/gmail.compose"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    check_deadlines(nfs_path="/data", service=service, api_key=api_key)
    check_vip_activity(service, hours=2, nfs_path="/data")
    print("Done.")


@app.function(
    schedule=modal.Cron("*/10 * * * *"),  # Every 10 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
)
def meeting_scan_periodic():
    """Detect meeting requests and check for calendar conflicts."""
    from execution.meeting_intel import run_meeting_intel
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Scanning for Meeting Requests...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.modify",
              "https://www.googleapis.com/auth/gmail.compose"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    run_meeting_intel(service, hours=1, api_key=api_key,
                      model_name="gemini-2.0-flash", nfs_path="/data",
                      do_scan=True, do_conflicts=True,
                      do_responses=True, do_briefing=False,
                      credentials_path=creds_path)
    print("Done.")


@app.function(
    schedule=modal.Cron("0 5 * * *"),  # Daily at 11 PM CST (5 AM UTC)
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
    ],
    network_file_systems={"/data": nfs},
)
def collect_daily_stats():
    """Collect daily email analytics snapshot."""
    from execution.email_analytics import collect_daily_snapshot
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Collecting Daily Stats...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    service = authenticate(creds_path, token_path, scopes)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    collect_daily_snapshot(service, today, nfs_path="/data")
    print("Done.")


@app.function(
    schedule=modal.Cron("0 4 * * 0"),  # Sunday 4 AM UTC (10 PM CST Saturday)
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
        modal.Secret.from_name("gemini-secrets")
    ],
    network_file_systems={"/data": nfs},
    timeout=1800,  # 30 min for full rebuild
)
def weekly_rebuild():
    """Weekly intelligence rebuild: contacts, analytics, attachments."""
    from execution.contact_intelligence import build_contact_profiles
    from execution.email_analytics import generate_report
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Starting Weekly Rebuild...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    service = authenticate(creds_path, token_path, scopes)

    api_key = os.environ.get("GEMINI_API_KEY")

    # Rebuild contacts
    print("Rebuilding contact intelligence...")
    from datetime import timedelta
    six_months_ago = (datetime.now() - timedelta(days=180)).strftime("%Y/%m/%d")
    build_contact_profiles(service, six_months_ago, api_key,
                           "gemini-2.0-flash", nfs_path="/data")

    # Generate weekly report
    print("Generating weekly analytics report...")
    generate_report("weekly", nfs_path="/data")

    print("Weekly rebuild complete.")


@app.function(
    schedule=modal.Cron("*/30 * * * *"),  # Every 30 minutes
    secrets=[
        modal.Secret.from_name("gmail-secrets"),
    ],
    network_file_systems={"/data": nfs},
)
def attachment_scan_periodic():
    """Catalog new email attachments."""
    from execution.attachment_intel import scan_attachments, check_missing_attachments
    from execution.gmail_utils import authenticate

    print(f"[{datetime.now()}] Scanning Attachments...")
    creds_path, token_path = setup_credentials()

    scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    service = authenticate(creds_path, token_path, scopes)

    scan_attachments(service, days=1, nfs_path="/data")
    check_missing_attachments(service, hours=1)
    print("Done.")


# ---------------------------------------------------------------------------
# Manual Entrypoints / Testing
# ---------------------------------------------------------------------------

@app.local_entrypoint()
def upload_data():
    """Upload local data files to Modal NFS."""
    import pathlib

    # Paths relative to modal_app.py (root)
    root = pathlib.Path(__file__).parent
    style_db = root / ".agent" / "skills" / "email-organizer" / "data" / "email_style_db.json"
    rules = root / ".agent" / "skills" / "email-organizer" / "data" / "rules.json"

    # Upload Style DB
    if style_db.exists():
        print(f"Uploading {style_db.name}...")
        with open(style_db, "rb") as f:
            nfs.write_file("email_style_db.json", f)
        print("  ✓ Success")
    else:
        print(f"  ⚠ Skipping {style_db.name} (not found locally)")

    # Upload Rules
    if rules.exists():
        print(f"Uploading {rules.name}...")
        with open(rules, "rb") as f:
            nfs.write_file("rules.json", f)
        print("  ✓ Success")
    else:
        print(f"  ⚠ Skipping {rules.name} (not found locally)")


@app.local_entrypoint()
def test_all(dry_run: bool = False):
    """Run all tasks manually once for testing."""
    if dry_run:
        print("Running in DRY RUN mode...")

    tasks = [
        ("Organize", organize_daily),
        ("Cleanup", cleanup_daily),
        ("Drafter", draft_responses_periodic),
        ("Thread Analysis", thread_analysis_periodic),
        ("Briefing", daily_briefing_task),
        ("Follow-up Tracker", followup_tracker_periodic),
        ("Draft Outcomes", check_draft_outcomes),
        ("Deadline Check", deadline_check_periodic),
        ("Meeting Scan", meeting_scan_periodic),
        ("Daily Stats", collect_daily_stats),
        ("Attachment Scan", attachment_scan_periodic),
    ]

    for name, func in tasks:
        print(f"\nTesting {name}...")
        try:
            if name in ("Briefing", "Thread Analysis", "Draft Outcomes",
                        "Deadline Check", "Meeting Scan", "Daily Stats",
                        "Attachment Scan"):
                func.remote()
            else:
                func.remote(dry_run=dry_run)
            print(f"  ✓ {name} succeeded")
        except Exception as e:
            print(f"  ✗ {name} failed: {e}")
