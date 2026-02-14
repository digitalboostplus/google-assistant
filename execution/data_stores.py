#!/usr/bin/env python3
"""
Persistent Data Stores
----------------------
Central data access layer for all JSON stores used by the email intelligence system.
Handles schema versioning, atomic writes, and path resolution for both
local (.tmp/) and Modal NFS (/data) environments.
"""

import os
import json
from datetime import datetime, timezone
from execution.gmail_utils import atomic_json_write, atomic_jsonl_append, load_json


# ---------------------------------------------------------------------------
# Path Resolution
# ---------------------------------------------------------------------------

def _resolve_path(filename: str, nfs_path: str = None) -> str:
    """Resolve a data file path for local or NFS storage."""
    if nfs_path:
        return os.path.join(nfs_path, filename)
    # Local fallback: .tmp/ relative to repo root
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tmp_dir = os.path.join(root, ".tmp", "data")
    os.makedirs(tmp_dir, exist_ok=True)
    return os.path.join(tmp_dir, filename)


# ---------------------------------------------------------------------------
# Contact Store
# ---------------------------------------------------------------------------

CONTACTS_SCHEMA_VERSION = 1

def load_contacts(nfs_path: str = None) -> dict:
    """Load contact intelligence data.

    Returns:
        {
            "schema_version": 1,
            "updated_at": "ISO datetime",
            "contacts": { "email@domain.com": { ... contact profile ... } }
        }
    """
    path = _resolve_path("contacts.json", nfs_path)
    data = load_json(path, {
        "schema_version": CONTACTS_SCHEMA_VERSION,
        "updated_at": None,
        "contacts": {}
    })
    if "contacts" not in data:
        data["contacts"] = {}
    return data


def save_contacts(data: dict, nfs_path: str = None):
    """Save contact intelligence data atomically."""
    data["schema_version"] = CONTACTS_SCHEMA_VERSION
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("contacts.json", nfs_path)
    atomic_json_write(path, data)


def get_contact(email: str, nfs_path: str = None) -> dict:
    """Get a single contact profile by email, or empty dict if not found."""
    data = load_contacts(nfs_path)
    return data["contacts"].get(email.lower(), {})


def upsert_contact(email: str, profile: dict, nfs_path: str = None):
    """Update or insert a contact profile."""
    data = load_contacts(nfs_path)
    email = email.lower()
    if email in data["contacts"]:
        data["contacts"][email].update(profile)
    else:
        data["contacts"][email] = profile
    save_contacts(data, nfs_path)


# ---------------------------------------------------------------------------
# Thread State Store
# ---------------------------------------------------------------------------

THREAD_STATE_SCHEMA_VERSION = 1

# Valid thread states
THREAD_STATES = {
    "NEW", "BALL_IN_YOUR_COURT", "RESPONDED",
    "WAITING_FOR_THEM", "RESOLVED", "OVERDUE"
}


def load_thread_states(nfs_path: str = None) -> dict:
    """Load thread state tracking data.

    Returns:
        {
            "schema_version": 1,
            "updated_at": "ISO datetime",
            "threads": { "thread_id": { ... thread state ... } }
        }
    """
    path = _resolve_path("thread_state.json", nfs_path)
    data = load_json(path, {
        "schema_version": THREAD_STATE_SCHEMA_VERSION,
        "updated_at": None,
        "threads": {}
    })
    if "threads" not in data:
        data["threads"] = {}
    return data


def save_thread_states(data: dict, nfs_path: str = None):
    """Save thread state data atomically."""
    data["schema_version"] = THREAD_STATE_SCHEMA_VERSION
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("thread_state.json", nfs_path)
    atomic_json_write(path, data)


def get_thread_state(thread_id: str, nfs_path: str = None) -> dict:
    """Get state for a specific thread."""
    data = load_thread_states(nfs_path)
    return data["threads"].get(thread_id, {})


def upsert_thread_state(thread_id: str, state: dict, nfs_path: str = None):
    """Update or insert a thread state."""
    data = load_thread_states(nfs_path)
    if thread_id in data["threads"]:
        data["threads"][thread_id].update(state)
    else:
        data["threads"][thread_id] = state
    save_thread_states(data, nfs_path)


# ---------------------------------------------------------------------------
# Sender Scores Store
# ---------------------------------------------------------------------------

SENDER_SCORES_SCHEMA_VERSION = 1


def load_sender_scores(nfs_path: str = None) -> dict:
    """Load adaptive sender scoring data.

    Returns:
        {
            "schema_version": 1,
            "updated_at": "ISO datetime",
            "scores": {
                "email@domain.com": {
                    "score": float,
                    "reply_rate": float,
                    "avg_reply_speed_hours": float,
                    "ignored_count": int,
                    "replied_count": int,
                    "draft_approved_count": int,
                    "draft_rejected_count": int,
                    "last_updated": "ISO datetime"
                }
            }
        }
    """
    path = _resolve_path("sender_scores.json", nfs_path)
    data = load_json(path, {
        "schema_version": SENDER_SCORES_SCHEMA_VERSION,
        "updated_at": None,
        "scores": {}
    })
    if "scores" not in data:
        data["scores"] = {}
    return data


def save_sender_scores(data: dict, nfs_path: str = None):
    """Save sender scores atomically."""
    data["schema_version"] = SENDER_SCORES_SCHEMA_VERSION
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("sender_scores.json", nfs_path)
    atomic_json_write(path, data)


def update_sender_score(email: str, updates: dict, nfs_path: str = None):
    """Update a sender's score entry."""
    data = load_sender_scores(nfs_path)
    email = email.lower()
    if email not in data["scores"]:
        data["scores"][email] = {
            "score": 50.0,
            "reply_rate": 0.0,
            "avg_reply_speed_hours": 0.0,
            "ignored_count": 0,
            "replied_count": 0,
            "draft_approved_count": 0,
            "draft_rejected_count": 0,
            "last_updated": None,
        }
    data["scores"][email].update(updates)
    data["scores"][email]["last_updated"] = datetime.now(timezone.utc).isoformat()
    save_sender_scores(data, nfs_path)


# ---------------------------------------------------------------------------
# Draft Tracker (Append-Only Log)
# ---------------------------------------------------------------------------

def log_draft_event(event: dict, nfs_path: str = None):
    """Append a draft tracking event to the JSONL log.

    Event fields:
        thread_id, draft_id, sender_email, subject,
        action (created/sent/edited/deleted),
        created_at, resolved_at
    """
    event["logged_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("draft_tracker.jsonl", nfs_path)
    atomic_jsonl_append(path, event)


def load_draft_events(nfs_path: str = None, last_n: int = 200) -> list:
    """Load recent draft tracking events."""
    path = _resolve_path("draft_tracker.jsonl", nfs_path)
    if not os.path.exists(path):
        return []
    events = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except OSError:
        return []
    return events[-last_n:]


# ---------------------------------------------------------------------------
# Deadlines Store
# ---------------------------------------------------------------------------

DEADLINES_SCHEMA_VERSION = 1


def load_deadlines(nfs_path: str = None) -> dict:
    """Load deadline tracking data.

    Returns:
        {
            "schema_version": 1,
            "updated_at": "ISO datetime",
            "deadlines": [
                {
                    "email_id": str,
                    "thread_id": str,
                    "subject": str,
                    "sender": str,
                    "deadline_text": str,
                    "deadline_date": str (ISO or "none"),
                    "confidence": float,
                    "reminder_sent": bool,
                    "created_at": str,
                    "status": "active" | "reminded" | "passed" | "dismissed"
                }
            ]
        }
    """
    path = _resolve_path("deadlines.json", nfs_path)
    data = load_json(path, {
        "schema_version": DEADLINES_SCHEMA_VERSION,
        "updated_at": None,
        "deadlines": []
    })
    if "deadlines" not in data:
        data["deadlines"] = []
    return data


def save_deadlines(data: dict, nfs_path: str = None):
    """Save deadline data atomically."""
    data["schema_version"] = DEADLINES_SCHEMA_VERSION
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("deadlines.json", nfs_path)
    atomic_json_write(path, data)


def add_deadline(deadline: dict, nfs_path: str = None):
    """Add a new deadline entry."""
    data = load_deadlines(nfs_path)
    deadline["created_at"] = datetime.now(timezone.utc).isoformat()
    deadline.setdefault("status", "active")
    deadline.setdefault("reminder_sent", False)
    data["deadlines"].append(deadline)
    save_deadlines(data, nfs_path)


# ---------------------------------------------------------------------------
# Analytics Store
# ---------------------------------------------------------------------------

ANALYTICS_SCHEMA_VERSION = 1


def load_analytics(nfs_path: str = None) -> dict:
    """Load email analytics data (daily snapshots)."""
    path = _resolve_path("analytics/email_stats.json", nfs_path)
    data = load_json(path, {
        "schema_version": ANALYTICS_SCHEMA_VERSION,
        "snapshots": []
    })
    if "snapshots" not in data:
        data["snapshots"] = []
    return data


def save_analytics(data: dict, nfs_path: str = None):
    """Save analytics data atomically."""
    data["schema_version"] = ANALYTICS_SCHEMA_VERSION
    path = _resolve_path("analytics/email_stats.json", nfs_path)
    atomic_json_write(path, data)


def add_daily_snapshot(snapshot: dict, nfs_path: str = None):
    """Add a daily analytics snapshot."""
    data = load_analytics(nfs_path)
    snapshot["collected_at"] = datetime.now(timezone.utc).isoformat()
    data["snapshots"].append(snapshot)
    # Keep last 90 days
    data["snapshots"] = data["snapshots"][-90:]
    save_analytics(data, nfs_path)


# ---------------------------------------------------------------------------
# Follow-ups Store
# ---------------------------------------------------------------------------

FOLLOWUPS_SCHEMA_VERSION = 1


def load_followups(nfs_path: str = None) -> dict:
    """Load follow-up tracking data.

    Returns:
        {
            "schema_version": 1,
            "updated_at": "ISO datetime",
            "followups": [
                {
                    "thread_id": str,
                    "email_id": str,
                    "subject": str,
                    "recipient": str,
                    "sent_at": str,
                    "urgency": str,
                    "days_waiting": int,
                    "nudge_count": int,
                    "last_nudge_at": str or None,
                    "status": "waiting" | "replied" | "nudged" | "closed"
                }
            ]
        }
    """
    path = _resolve_path("followups.json", nfs_path)
    data = load_json(path, {
        "schema_version": FOLLOWUPS_SCHEMA_VERSION,
        "updated_at": None,
        "followups": []
    })
    if "followups" not in data:
        data["followups"] = []
    return data


def save_followups(data: dict, nfs_path: str = None):
    """Save follow-up data atomically."""
    data["schema_version"] = FOLLOWUPS_SCHEMA_VERSION
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _resolve_path("followups.json", nfs_path)
    atomic_json_write(path, data)


# ---------------------------------------------------------------------------
# Email Templates Store
# ---------------------------------------------------------------------------

TEMPLATES_SCHEMA_VERSION = 1


def load_templates(nfs_path: str = None) -> dict:
    """Load email composition templates.

    Returns:
        {
            "schema_version": 1,
            "templates": [
                {
                    "id": str,
                    "name": str,
                    "category": str,
                    "subject_template": str,
                    "body_template": str,
                    "placeholders": [str],
                    "usage_count": int,
                    "created_at": str,
                    "last_used": str or None
                }
            ]
        }
    """
    path = _resolve_path("email_templates.json", nfs_path)
    data = load_json(path, {
        "schema_version": TEMPLATES_SCHEMA_VERSION,
        "templates": []
    })
    if "templates" not in data:
        data["templates"] = []
    return data


def save_templates(data: dict, nfs_path: str = None):
    """Save template data atomically."""
    data["schema_version"] = TEMPLATES_SCHEMA_VERSION
    path = _resolve_path("email_templates.json", nfs_path)
    atomic_json_write(path, data)
