import json
import os
import sys
import time
from datetime import datetime

try:
    import google.generativeai as genai
    from google.generativeai.types import HarmCategory, HarmBlockThreshold
except ImportError:
    print("[ERROR] Missing google-generativeai. Install with: pip install google-generativeai")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Schema Definition
# ---------------------------------------------------------------------------

ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {
            "type": "string",
            "enum": ["meeting_request", "action_required", "question", "FYI", "newsletter", "spam", "other"]
        },
        "priority": {
            "type": "string",
            "enum": ["high", "medium", "low"]
        },
        "is_urgent": {"type": "boolean"},
        "summary": {"type": "string"},
        "action_items": {
            "type": "array",
            "items": {"type": "string"}
        },
        "questions_asked": {
            "type": "array",
            "items": {"type": "string"}
        },
        "meeting_details": {
            "type": "object",
            "properties": {
                "is_meeting": {"type": "boolean"},
                "proposed_times": {
                    "type": "array",
                    "items": {"type": "string"}
                },
                "topic": {"type": "string"}
            }
        },
        "suggested_reply_strategy": {
            "type": "string",
            "enum": ["accept_meeting", "decline_meeting", "answer_questions", "confirm_receipt", "ignore"]
        },
        # --- New fields (Phase 1C) ---
        "deadline_details": {
            "type": "object",
            "properties": {
                "has_deadline": {"type": "boolean"},
                "deadline_text": {"type": "string"},
                "deadline_date": {"type": "string"},
                "confidence": {"type": "number"}
            }
        },
        "emotional_tone": {
            "type": "string",
            "enum": ["neutral", "positive", "frustrated", "urgent", "formal"]
        },
        "requires_your_input": {"type": "boolean"},
        "followup_urgency": {
            "type": "string",
            "enum": ["client_critical", "business", "professional", "casual", "none"]
        }
    },
    "required": ["category", "priority", "summary", "action_items", "questions_asked"]
}

# Batch schema: wraps multiple analyses in a single response
BATCH_ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "analyses": {
            "type": "array",
            "items": ANALYSIS_SCHEMA
        }
    },
    "required": ["analyses"]
}

# ---------------------------------------------------------------------------
# Safe Fallback
# ---------------------------------------------------------------------------

def _safe_fallback() -> dict:
    """Return a safe fallback analysis result."""
    return {
        "category": "other",
        "priority": "low",
        "is_urgent": False,
        "summary": "Analysis failed",
        "action_items": [],
        "questions_asked": [],
        "meeting_details": {"is_meeting": False, "proposed_times": [], "topic": ""},
        "suggested_reply_strategy": "ignore",
        "deadline_details": {"has_deadline": False, "deadline_text": "", "deadline_date": "none", "confidence": 0.0},
        "emotional_tone": "neutral",
        "requires_your_input": False,
        "followup_urgency": "none"
    }


# ---------------------------------------------------------------------------
# Analysis Engine
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = """You are an expert Executive Assistant analyzing emails for Brian Acquisto.
Extract structured data precisely:
- 'action_items': explicit actions requested of Brian. Empty list if none.
- 'questions_asked': direct questions requiring Brian's answer. Empty list if none.
- 'meeting_details': detect meeting proposals, proposed times, and topics.
- 'deadline_details': detect deadlines mentioned in the email. Parse natural language dates
  (e.g., "by Friday" -> next Friday's ISO date, "end of month" -> last day of current month).
  Set confidence 0.0-1.0 based on how explicit the deadline is.
- 'emotional_tone': detect the sender's emotional state from their writing style.
- 'requires_your_input': true if the email cannot progress without Brian's response.
- 'followup_urgency': how urgently this needs follow-up if Brian doesn't respond.
  client_critical = paying client waiting on deliverable. business = business-critical.
  professional = normal work. casual = social/low-stakes. none = no follow-up needed."""


def analyze_email(email_body: str, subject: str, sender: str, api_key: str,
                  model_name: str = "gemini-2.0-flash") -> dict:
    """
    Analyze an email using Gemini to extract structured data.
    Returns a dict matching ANALYSIS_SCHEMA.
    """
    if not api_key:
        raise ValueError("API Key is required for analysis.")

    genai.configure(api_key=api_key)

    generation_config = {
        "temperature": 0.2,
        "response_mime_type": "application/json",
        "response_schema": ANALYSIS_SCHEMA
    }

    model = genai.GenerativeModel(
        model_name=model_name,
        generation_config=generation_config,
        system_instruction=SYSTEM_INSTRUCTION
    )

    prompt = f"""Analyze this email:

From: {sender}
Subject: {subject}
Body:
{email_body[:5000]}"""

    try:
        response = model.generate_content(prompt)
        result = json.loads(response.text)
        # Ensure all new fields have defaults
        result.setdefault("deadline_details", {"has_deadline": False, "deadline_text": "", "deadline_date": "none", "confidence": 0.0})
        result.setdefault("emotional_tone", "neutral")
        result.setdefault("requires_your_input", False)
        result.setdefault("followup_urgency", "none")
        return result
    except Exception as e:
        print(f"[Analysis Error] {e}")
        return _safe_fallback()


def batch_analyze_emails(emails: list, api_key: str,
                         model_name: str = "gemini-2.0-flash",
                         batch_size: int = 5) -> list:
    """Analyze multiple emails in a single Gemini call for efficiency.

    Processes emails in batches (default 5 per call) to balance
    token limits with API call reduction.

    Args:
        emails: List of dicts with 'body', 'subject', 'from' keys
        api_key: Gemini API key
        model_name: Model to use
        batch_size: Emails per API call (5-10 recommended)

    Returns:
        List of analysis dicts, one per input email (same order)
    """
    if not api_key:
        raise ValueError("API Key is required for analysis.")
    if not emails:
        return []

    genai.configure(api_key=api_key)

    all_results = []

    for start in range(0, len(emails), batch_size):
        batch = emails[start:start + batch_size]

        # Build batch prompt
        email_texts = []
        for i, email in enumerate(batch):
            body = email.get("body", "")[:3000]  # shorter per-email for batching
            subject = email.get("subject", "(no subject)")
            sender = email.get("from", "unknown")
            email_texts.append(
                f"--- EMAIL {i + 1} ---\n"
                f"From: {sender}\n"
                f"Subject: {subject}\n"
                f"Body:\n{body}\n"
            )

        prompt = (
            f"Analyze each of the following {len(batch)} emails. "
            f"Return an 'analyses' array with exactly {len(batch)} analysis objects, "
            f"one per email in the same order.\n\n"
            + "\n".join(email_texts)
        )

        generation_config = {
            "temperature": 0.2,
            "response_mime_type": "application/json",
            "response_schema": BATCH_ANALYSIS_SCHEMA
        }

        model = genai.GenerativeModel(
            model_name=model_name,
            generation_config=generation_config,
            system_instruction=SYSTEM_INSTRUCTION
        )

        try:
            response = model.generate_content(prompt)
            parsed = json.loads(response.text)
            analyses = parsed.get("analyses", [])

            # Ensure we have the right count with defaults
            while len(analyses) < len(batch):
                analyses.append(_safe_fallback())

            # Ensure new fields have defaults
            for a in analyses[:len(batch)]:
                a.setdefault("deadline_details", {"has_deadline": False, "deadline_text": "", "deadline_date": "none", "confidence": 0.0})
                a.setdefault("emotional_tone", "neutral")
                a.setdefault("requires_your_input", False)
                a.setdefault("followup_urgency", "none")

            all_results.extend(analyses[:len(batch)])
        except Exception as e:
            print(f"[Batch Analysis Error] {e}")
            all_results.extend([_safe_fallback() for _ in batch])

        # Rate limit between batches
        if start + batch_size < len(emails):
            time.sleep(1)

    return all_results


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--batch", action="store_true", help="Test batch analysis")
    args = parser.parse_args()

    sample_email = """
    Hi Brian,

    Can we hop on a call next Tuesday at 2pm EST to discuss the Q3 roadmap?
    Also, please send over the budget report by Friday.

    Thanks,
    Alice
    """

    if args.batch:
        sample_emails = [
            {"body": sample_email, "subject": "Q3 Roadmap", "from": "Alice <alice@example.com>"},
            {"body": "Hey Brian, just checking in on the KSOA website updates. Any progress?",
             "subject": "Re: KSOA Website", "from": "Gordie <gordie@gmail.com>"},
        ]
        print(f"Batch analyzing {len(sample_emails)} emails...")
        results = batch_analyze_emails(sample_emails, args.api_key)
        for i, r in enumerate(results):
            print(f"\n--- Email {i + 1} ---")
            print(json.dumps(r, indent=2))
    else:
        print("Analyzing sample email...")
        result = analyze_email(sample_email, "Q3 Roadmap", "Alice <alice@example.com>", args.api_key)
        print(json.dumps(result, indent=2))
