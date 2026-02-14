#!/usr/bin/env python3
"""
Email Analytics Dashboard
-------------------------
Collects daily email snapshots and generates weekly/monthly analytics reports.
Tracks volume trends, response times, inbox-zero streaks, follow-up success
rates, and draft approval rates.

Output: colored console report + markdown file.

Requirements:
    pip install google-auth-oauthlib google-api-python-client
"""

import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path

from execution.gmail_utils import (
    authenticate,
    parse_email_address,
    extract_sender_name,
    extract_sender_domain,
    fetch_emails_batch,
    Color,
    NO_COLOR,
    load_env_key,
    get_default_paths,
    get_user_email,
)
from execution.data_stores import (
    load_analytics,
    save_analytics,
    add_daily_snapshot,
    load_contacts,
    load_followups,
    load_draft_events,
)


# ---------------------------------------------------------------------------
# Category label mapping
# ---------------------------------------------------------------------------

CATEGORY_LABELS = {
    "CATEGORY_PERSONAL": "personal",
    "CATEGORY_SOCIAL": "social",
    "CATEGORY_PROMOTIONS": "promotions",
    "CATEGORY_UPDATES": "updates",
    "CATEGORY_FORUMS": "forums",
}


# ---------------------------------------------------------------------------
# Snapshot Collection
# ---------------------------------------------------------------------------

def collect_daily_snapshot(service, date_str: str, nfs_path: str, c) -> dict:
    """Collect email metrics for a specific day and persist as a daily snapshot.

    Args:
        service: Authenticated Gmail API service object.
        date_str: Date to collect for, in YYYY-MM-DD format.
        nfs_path: NFS storage path (None for local .tmp/).
        c: Color object for console output.

    Returns:
        The snapshot dict that was saved.
    """
    date = datetime.strptime(date_str, "%Y-%m-%d").date()
    next_day = date + timedelta(days=1)

    # Format dates for Gmail query (YYYY/MM/DD)
    date_query = date.strftime("%Y/%m/%d")
    next_day_query = next_day.strftime("%Y/%m/%d")

    # --- Inbox count (current) ---
    print(f"  Querying inbox size...")
    try:
        inbox_result = (
            service.users()
            .messages()
            .list(userId="me", q="in:inbox", maxResults=1)
            .execute()
        )
        inbox_count = inbox_result.get("resultSizeEstimate", 0)
    except Exception as e:
        print(f"  {c.YELLOW}Warning: Could not get inbox count: {e}{c.RESET}")
        inbox_count = 0

    # --- Unread count ---
    print(f"  Querying unread count...")
    try:
        unread_result = (
            service.users()
            .messages()
            .list(userId="me", q="in:inbox is:unread", maxResults=1)
            .execute()
        )
        unread_count = unread_result.get("resultSizeEstimate", 0)
    except Exception as e:
        print(f"  {c.YELLOW}Warning: Could not get unread count: {e}{c.RESET}")
        unread_count = 0

    # --- Received emails for the day ---
    print(f"  Fetching received emails for {date_str}...")
    received_query = f"after:{date_query} before:{next_day_query}"
    received_emails = fetch_emails_batch(
        service,
        query=received_query,
        fmt="metadata",
        metadata_headers=["From", "Date"],
        c=c,
    )
    received_count = len(received_emails)

    # --- Sent emails for the day ---
    print(f"  Fetching sent emails for {date_str}...")
    sent_query = f"in:sent after:{date_query} before:{next_day_query}"
    sent_emails = fetch_emails_batch(
        service,
        query=sent_query,
        fmt="metadata",
        metadata_headers=["To", "Date", "In-Reply-To"],
        c=c,
    )
    sent_count = len(sent_emails)

    # --- Category distribution ---
    category_distribution = Counter()
    for email in received_emails:
        labels = email.get("labels", [])
        categorized = False
        for label_id, cat_name in CATEGORY_LABELS.items():
            if label_id in labels:
                category_distribution[cat_name] += 1
                categorized = True
                break
        if not categorized:
            category_distribution["other"] += 1

    # --- Top senders ---
    sender_counter = Counter()
    for email in received_emails:
        from_header = email.get("from", "unknown")
        sender_name = extract_sender_name(from_header)
        sender_counter[sender_name] += 1

    top_senders = [
        {"name": name, "count": count}
        for name, count in sender_counter.most_common(5)
    ]

    # --- Average response time ---
    avg_response_time_hours = _calculate_avg_response_time(
        service, received_emails, sent_emails, c
    )

    # --- Build and save snapshot ---
    snapshot = {
        "date": date_str,
        "inbox_count": inbox_count,
        "received_count": received_count,
        "sent_count": sent_count,
        "avg_response_time_hours": avg_response_time_hours,
        "category_distribution": dict(category_distribution),
        "top_senders": top_senders,
        "unread_count": unread_count,
    }

    add_daily_snapshot(snapshot, nfs_path)
    print(f"  {c.GREEN}Snapshot saved for {date_str}{c.RESET}")
    return snapshot


def _calculate_avg_response_time(service, received_emails, sent_emails, c) -> float:
    """Estimate average response time in hours by matching sent replies to received threads.

    Looks at sent emails that reference a received thread and computes the
    time delta between the last received message in that thread and the reply.
    """
    if not sent_emails or not received_emails:
        return 0.0

    # Map thread_id -> earliest received date for that day
    thread_received = {}
    for email in received_emails:
        tid = email.get("thread_id", "")
        email_date = email.get("date")
        if not tid or not email_date:
            continue
        if tid not in thread_received or email_date < thread_received[tid]:
            thread_received[tid] = email_date

    # Match sent emails to threads that had received messages
    response_times = []
    for email in sent_emails:
        tid = email.get("thread_id", "")
        sent_date = email.get("date")
        if not tid or not sent_date or tid not in thread_received:
            continue
        received_date = thread_received[tid]
        delta = (sent_date - received_date).total_seconds() / 3600.0
        # Only count positive deltas under 48 hours (reasonable response window)
        if 0 < delta < 48:
            response_times.append(delta)

    if not response_times:
        return 0.0

    avg = sum(response_times) / len(response_times)
    return round(avg, 1)


# ---------------------------------------------------------------------------
# Report Generation
# ---------------------------------------------------------------------------

def generate_report(period: str, nfs_path: str, c, output_dir: str = None) -> dict:
    """Generate an analytics report for the given period.

    Args:
        period: One of "daily", "weekly", "monthly".
        nfs_path: NFS storage path (None for local .tmp/).
        c: Color object for console output.
        output_dir: Directory for markdown report (default: .tmp/analytics).

    Returns:
        Report dict with computed metrics.
    """
    if output_dir is None:
        root = Path(__file__).parent.parent.resolve()
        output_dir = str(root / ".tmp" / "analytics")

    analytics = load_analytics(nfs_path)
    snapshots = analytics.get("snapshots", [])

    if not snapshots:
        print(f"  {c.YELLOW}No snapshots found. Run --collect first.{c.RESET}")
        return {}

    # Select snapshots for the period
    if period == "daily":
        current_snapshots = snapshots[-1:]
        previous_snapshots = snapshots[-2:-1]
        period_label = "Daily"
    elif period == "weekly":
        current_snapshots = snapshots[-7:]
        previous_snapshots = snapshots[-14:-7]
        period_label = "Weekly"
    else:  # monthly
        current_snapshots = snapshots[-30:]
        previous_snapshots = snapshots[-60:-30]
        period_label = "Monthly"

    # --- Volume trends ---
    total_received = sum(s.get("received_count", 0) for s in current_snapshots)
    total_sent = sum(s.get("sent_count", 0) for s in current_snapshots)
    days_count = max(len(current_snapshots), 1)
    avg_received_per_day = round(total_received / days_count, 1)
    avg_sent_per_day = round(total_sent / days_count, 1)

    prev_received = sum(s.get("received_count", 0) for s in previous_snapshots)
    prev_sent = sum(s.get("sent_count", 0) for s in previous_snapshots)
    prev_days = max(len(previous_snapshots), 1)
    prev_avg_received = round(prev_received / prev_days, 1) if previous_snapshots else None
    prev_avg_sent = round(prev_sent / prev_days, 1) if previous_snapshots else None

    # --- Inbox zero streak ---
    inbox_zero_streak = 0
    for s in reversed(current_snapshots):
        if s.get("inbox_count", 999) < 5:
            inbox_zero_streak += 1
        else:
            break

    # --- Response time trends ---
    response_times = [
        s.get("avg_response_time_hours", 0)
        for s in current_snapshots
        if s.get("avg_response_time_hours", 0) > 0
    ]
    avg_response_time = (
        round(sum(response_times) / len(response_times), 1)
        if response_times
        else 0.0
    )

    prev_response_times = [
        s.get("avg_response_time_hours", 0)
        for s in previous_snapshots
        if s.get("avg_response_time_hours", 0) > 0
    ]
    prev_avg_response_time = (
        round(sum(prev_response_times) / len(prev_response_times), 1)
        if prev_response_times
        else None
    )

    # --- Category distribution (aggregated) ---
    category_totals = Counter()
    for s in current_snapshots:
        for cat, count in s.get("category_distribution", {}).items():
            category_totals[cat] += count

    # --- Top senders (aggregated) ---
    sender_totals = Counter()
    for s in current_snapshots:
        for sender_entry in s.get("top_senders", []):
            sender_totals[sender_entry["name"]] += sender_entry["count"]
    top_senders = [
        {"name": name, "count": count}
        for name, count in sender_totals.most_common(10)
    ]

    # --- Follow-up success rate ---
    followups_data = load_followups(nfs_path)
    followups = followups_data.get("followups", [])
    total_followups = len(followups)
    replied_followups = sum(1 for f in followups if f.get("status") == "replied")
    followup_success_rate = (
        round(replied_followups / total_followups * 100, 1)
        if total_followups > 0
        else 0.0
    )

    # --- Draft approval rate ---
    draft_events = load_draft_events(nfs_path)
    drafts_created = sum(1 for e in draft_events if e.get("action") == "created")
    drafts_sent = sum(1 for e in draft_events if e.get("action") == "sent")
    drafts_deleted = sum(1 for e in draft_events if e.get("action") == "deleted")
    draft_approval_rate = (
        round(drafts_sent / drafts_created * 100, 1)
        if drafts_created > 0
        else 0.0
    )

    # --- Latest inbox count ---
    latest_inbox = current_snapshots[-1].get("inbox_count", 0) if current_snapshots else 0
    latest_unread = current_snapshots[-1].get("unread_count", 0) if current_snapshots else 0

    # --- Daily breakdown for charts ---
    daily_breakdown = []
    for s in current_snapshots:
        daily_breakdown.append({
            "date": s.get("date", ""),
            "received": s.get("received_count", 0),
            "sent": s.get("sent_count", 0),
            "inbox": s.get("inbox_count", 0),
            "unread": s.get("unread_count", 0),
        })

    # --- Assemble report ---
    report = {
        "period": period,
        "period_label": period_label,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "days_covered": len(current_snapshots),
        "current_inbox_count": latest_inbox,
        "current_unread_count": latest_unread,
        "total_received": total_received,
        "total_sent": total_sent,
        "avg_received_per_day": avg_received_per_day,
        "avg_sent_per_day": avg_sent_per_day,
        "prev_avg_received_per_day": prev_avg_received,
        "prev_avg_sent_per_day": prev_avg_sent,
        "avg_response_time_hours": avg_response_time,
        "prev_avg_response_time_hours": prev_avg_response_time,
        "inbox_zero_streak": inbox_zero_streak,
        "category_distribution": dict(category_totals),
        "top_senders": top_senders,
        "followup_success_rate": followup_success_rate,
        "total_followups": total_followups,
        "replied_followups": replied_followups,
        "draft_approval_rate": draft_approval_rate,
        "drafts_created": drafts_created,
        "drafts_sent": drafts_sent,
        "drafts_deleted": drafts_deleted,
        "daily_breakdown": daily_breakdown,
    }

    _print_analytics_report(report, period, c)
    _save_analytics_report(report, period, output_dir)

    return report


# ---------------------------------------------------------------------------
# Console Output
# ---------------------------------------------------------------------------

def _trend_indicator(current: float, previous: float | None, lower_is_better: bool = False) -> str:
    """Return a trend arrow comparing current to previous value."""
    if previous is None or previous == 0:
        return ""
    pct_change = ((current - previous) / previous) * 100
    if abs(pct_change) < 3:
        return " (->)"
    if pct_change > 0:
        arrow = "^" if not lower_is_better else "v"
        color_hint = "worse" if lower_is_better else "better"
    else:
        arrow = "v" if not lower_is_better else "^"
        color_hint = "better" if lower_is_better else "worse"
    return f" ({arrow} {abs(pct_change):.0f}%)"


def _bar(value: int, max_value: int, width: int = 20) -> str:
    """Render a simple text bar chart segment."""
    if max_value <= 0:
        return ""
    filled = min(int((value / max_value) * width), width)
    return "█" * filled + "░" * (width - filled)


def _print_analytics_report(report: dict, period: str, c):
    """Print a formatted analytics report to the console."""
    label = report.get("period_label", period.title())
    days = report.get("days_covered", 0)

    print()
    print(f"{c.BOLD}{c.UNDERLINE}Email Analytics — {label} Report{c.RESET}")
    print(f"{c.DIM}Covering {days} day(s) | Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{c.RESET}")
    print()

    # --- Current State ---
    print(f"{c.BOLD}  Current State{c.RESET}")
    print(f"  {'─' * 45}")
    inbox = report.get("current_inbox_count", 0)
    unread = report.get("current_unread_count", 0)
    inbox_color = c.GREEN if inbox < 10 else (c.YELLOW if inbox < 30 else c.RED)
    print(f"  Inbox:    {inbox_color}{c.BOLD}{inbox}{c.RESET} messages")
    print(f"  Unread:   {c.BOLD}{unread}{c.RESET}")
    streak = report.get("inbox_zero_streak", 0)
    if streak > 0:
        print(f"  Streak:   {c.GREEN}{streak} day(s) near inbox zero (<5){c.RESET}")
    print()

    # --- Volume Trends ---
    print(f"{c.BOLD}  Volume Trends{c.RESET}")
    print(f"  {'─' * 45}")
    avg_recv = report.get("avg_received_per_day", 0)
    avg_sent = report.get("avg_sent_per_day", 0)
    recv_trend = _trend_indicator(avg_recv, report.get("prev_avg_received_per_day"))
    sent_trend = _trend_indicator(avg_sent, report.get("prev_avg_sent_per_day"))

    print(f"  Received: {c.BOLD}{report.get('total_received', 0)}{c.RESET} total, {avg_recv}/day{recv_trend}")
    print(f"  Sent:     {c.BOLD}{report.get('total_sent', 0)}{c.RESET} total, {avg_sent}/day{sent_trend}")

    # Daily breakdown bars
    breakdown = report.get("daily_breakdown", [])
    if len(breakdown) > 1:
        max_vol = max(
            max(d.get("received", 0) for d in breakdown),
            max(d.get("sent", 0) for d in breakdown),
            1,
        )
        print()
        for day in breakdown:
            date_short = day.get("date", "")[-5:]  # MM-DD
            recv = day.get("received", 0)
            sent = day.get("sent", 0)
            print(f"  {date_short}  R {_bar(recv, max_vol, 15)} {recv:>3}")
            print(f"         S {_bar(sent, max_vol, 15)} {sent:>3}")
    print()

    # --- Response Time ---
    print(f"{c.BOLD}  Response Time{c.RESET}")
    print(f"  {'─' * 45}")
    avg_rt = report.get("avg_response_time_hours", 0)
    rt_trend = _trend_indicator(
        avg_rt, report.get("prev_avg_response_time_hours"), lower_is_better=True
    )
    rt_color = c.GREEN if avg_rt < 2 else (c.YELLOW if avg_rt < 6 else c.RED)
    if avg_rt > 0:
        print(f"  Average:  {rt_color}{c.BOLD}{avg_rt}h{c.RESET}{rt_trend}")
    else:
        print(f"  Average:  {c.DIM}No response data{c.RESET}")
    print()

    # --- Category Distribution ---
    cat_dist = report.get("category_distribution", {})
    if cat_dist:
        print(f"{c.BOLD}  Category Distribution{c.RESET}")
        print(f"  {'─' * 45}")
        total_cat = sum(cat_dist.values()) or 1
        sorted_cats = sorted(cat_dist.items(), key=lambda x: -x[1])
        for cat_name, count in sorted_cats:
            pct = round(count / total_cat * 100)
            print(f"  {cat_name:<14} {_bar(count, total_cat, 15)} {count:>4} ({pct}%)")
        print()

    # --- Top Senders ---
    top_senders = report.get("top_senders", [])
    if top_senders:
        print(f"{c.BOLD}  Top Senders{c.RESET}")
        print(f"  {'─' * 45}")
        max_sender_count = top_senders[0]["count"] if top_senders else 1
        for i, sender in enumerate(top_senders[:10], 1):
            name = sender["name"][:25]
            count = sender["count"]
            print(f"  {i:>2}. {name:<25} {_bar(count, max_sender_count, 10)} {count}")
        print()

    # --- Follow-up & Draft Metrics ---
    print(f"{c.BOLD}  Follow-ups & Drafts{c.RESET}")
    print(f"  {'─' * 45}")

    fu_rate = report.get("followup_success_rate", 0)
    fu_total = report.get("total_followups", 0)
    fu_replied = report.get("replied_followups", 0)
    fu_color = c.GREEN if fu_rate >= 70 else (c.YELLOW if fu_rate >= 40 else c.RED)
    if fu_total > 0:
        print(f"  Follow-up success: {fu_color}{c.BOLD}{fu_rate}%{c.RESET} ({fu_replied}/{fu_total})")
    else:
        print(f"  Follow-up success: {c.DIM}No follow-ups tracked{c.RESET}")

    da_rate = report.get("draft_approval_rate", 0)
    da_created = report.get("drafts_created", 0)
    da_sent = report.get("drafts_sent", 0)
    da_deleted = report.get("drafts_deleted", 0)
    da_color = c.GREEN if da_rate >= 70 else (c.YELLOW if da_rate >= 40 else c.RED)
    if da_created > 0:
        print(
            f"  Draft approval:    {da_color}{c.BOLD}{da_rate}%{c.RESET} "
            f"({da_sent} sent, {da_deleted} deleted / {da_created} created)"
        )
    else:
        print(f"  Draft approval:    {c.DIM}No drafts tracked{c.RESET}")
    print()


# ---------------------------------------------------------------------------
# Markdown Report
# ---------------------------------------------------------------------------

def _save_analytics_report(report: dict, period: str, output_dir: str) -> str:
    """Save analytics report as a markdown file.

    Returns:
        Path to the saved markdown file.
    """
    os.makedirs(output_dir, exist_ok=True)
    label = report.get("period_label", period.title())
    date_stamp = datetime.now().strftime("%Y-%m-%d")
    filename = f"analytics-{period}-{date_stamp}.md"
    filepath = os.path.join(output_dir, filename)

    lines = []
    lines.append(f"# Email Analytics — {label} Report")
    lines.append(f"> Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | "
                 f"Covering {report.get('days_covered', 0)} day(s)")
    lines.append("")

    # --- Current State ---
    lines.append("## Current State")
    lines.append("")
    lines.append(f"| Metric | Value |")
    lines.append(f"|--------|-------|")
    lines.append(f"| **Inbox** | {report.get('current_inbox_count', 0)} messages |")
    lines.append(f"| **Unread** | {report.get('current_unread_count', 0)} |")
    streak = report.get("inbox_zero_streak", 0)
    if streak > 0:
        lines.append(f"| **Inbox Zero Streak** | {streak} day(s) |")
    lines.append("")

    # --- Volume Trends ---
    lines.append("## Volume Trends")
    lines.append("")
    lines.append(f"| Metric | Current | Previous | Change |")
    lines.append(f"|--------|---------|----------|--------|")

    avg_recv = report.get("avg_received_per_day", 0)
    prev_recv = report.get("prev_avg_received_per_day")
    recv_change = _markdown_change(avg_recv, prev_recv)
    prev_recv_str = f"{prev_recv}/day" if prev_recv is not None else "N/A"
    lines.append(f"| Received | {avg_recv}/day ({report.get('total_received', 0)} total) | {prev_recv_str} | {recv_change} |")

    avg_sent = report.get("avg_sent_per_day", 0)
    prev_sent = report.get("prev_avg_sent_per_day")
    sent_change = _markdown_change(avg_sent, prev_sent)
    prev_sent_str = f"{prev_sent}/day" if prev_sent is not None else "N/A"
    lines.append(f"| Sent | {avg_sent}/day ({report.get('total_sent', 0)} total) | {prev_sent_str} | {sent_change} |")
    lines.append("")

    # --- Daily Breakdown ---
    breakdown = report.get("daily_breakdown", [])
    if breakdown:
        lines.append("### Daily Breakdown")
        lines.append("")
        lines.append("| Date | Received | Sent | Inbox | Unread |")
        lines.append("|------|----------|------|-------|--------|")
        for day in breakdown:
            lines.append(
                f"| {day.get('date', '')} "
                f"| {day.get('received', 0)} "
                f"| {day.get('sent', 0)} "
                f"| {day.get('inbox', 0)} "
                f"| {day.get('unread', 0)} |"
            )
        lines.append("")

    # --- Response Time ---
    lines.append("## Response Time")
    lines.append("")
    avg_rt = report.get("avg_response_time_hours", 0)
    prev_rt = report.get("prev_avg_response_time_hours")
    if avg_rt > 0:
        rt_change = _markdown_change(avg_rt, prev_rt, lower_is_better=True)
        prev_rt_str = f"{prev_rt}h" if prev_rt is not None else "N/A"
        lines.append(f"- **Average response time:** {avg_rt}h (previous: {prev_rt_str}, {rt_change})")
    else:
        lines.append("- No response time data available for this period.")
    lines.append("")

    # --- Category Distribution ---
    cat_dist = report.get("category_distribution", {})
    if cat_dist:
        lines.append("## Category Distribution")
        lines.append("")
        lines.append("| Category | Count | % |")
        lines.append("|----------|-------|---|")
        total_cat = sum(cat_dist.values()) or 1
        sorted_cats = sorted(cat_dist.items(), key=lambda x: -x[1])
        for cat_name, count in sorted_cats:
            pct = round(count / total_cat * 100)
            lines.append(f"| {cat_name} | {count} | {pct}% |")
        lines.append("")

    # --- Top Senders ---
    top_senders = report.get("top_senders", [])
    if top_senders:
        lines.append("## Top Senders")
        lines.append("")
        lines.append("| # | Sender | Emails |")
        lines.append("|---|--------|--------|")
        for i, sender in enumerate(top_senders[:10], 1):
            name = sender["name"].replace("|", "\\|")
            lines.append(f"| {i} | {name} | {sender['count']} |")
        lines.append("")

    # --- Follow-ups & Drafts ---
    lines.append("## Follow-ups & Drafts")
    lines.append("")
    fu_rate = report.get("followup_success_rate", 0)
    fu_total = report.get("total_followups", 0)
    fu_replied = report.get("replied_followups", 0)
    if fu_total > 0:
        lines.append(f"- **Follow-up success rate:** {fu_rate}% ({fu_replied}/{fu_total})")
    else:
        lines.append("- No follow-ups tracked yet.")

    da_rate = report.get("draft_approval_rate", 0)
    da_created = report.get("drafts_created", 0)
    da_sent = report.get("drafts_sent", 0)
    da_deleted = report.get("drafts_deleted", 0)
    if da_created > 0:
        lines.append(
            f"- **Draft approval rate:** {da_rate}% "
            f"({da_sent} sent, {da_deleted} deleted / {da_created} created)"
        )
    else:
        lines.append("- No drafts tracked yet.")
    lines.append("")

    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"  Report saved: {filepath}")
    return filepath


def _markdown_change(current: float, previous: float | None, lower_is_better: bool = False) -> str:
    """Return a markdown-friendly trend description."""
    if previous is None or previous == 0:
        return "N/A"
    pct = ((current - previous) / previous) * 100
    if abs(pct) < 3:
        return "-> steady"
    direction = "up" if pct > 0 else "down"
    # Determine whether the change is good or bad
    if lower_is_better:
        quality = "worse" if pct > 0 else "better"
    else:
        quality = "better" if pct > 0 else "worse"
    symbol = "^" if pct > 0 else "v"
    return f"{symbol} {abs(pct):.0f}% {direction}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Email Analytics Dashboard — Collect snapshots and generate reports",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python execution/email_analytics.py --collect                     # Collect today's snapshot
  python execution/email_analytics.py --collect --date 2026-02-13   # Collect for specific date
  python execution/email_analytics.py --report                      # Weekly report (default)
  python execution/email_analytics.py --report --period monthly     # Monthly report
  python execution/email_analytics.py --report --period daily       # Daily report
  python execution/email_analytics.py --collect --report            # Collect + report in one run
        """,
    )
    parser.add_argument(
        "--collect", action="store_true",
        help="Collect a daily snapshot",
    )
    parser.add_argument(
        "--date", type=str, default=None,
        help="Date to collect snapshot for (YYYY-MM-DD, default: today)",
    )
    parser.add_argument(
        "--report", action="store_true",
        help="Generate an analytics report",
    )
    parser.add_argument(
        "--period", type=str, default="weekly",
        choices=["daily", "weekly", "monthly"],
        help="Report period (default: weekly)",
    )
    parser.add_argument(
        "--output-dir", type=str, default=None,
        help="Output directory for reports (default: .tmp/analytics)",
    )
    parser.add_argument(
        "--credentials", type=str, default=None,
        help="Path to credentials.json",
    )
    parser.add_argument(
        "--nfs-path", type=str, default=None,
        help="NFS path for data storage (default: local .tmp/data)",
    )
    parser.add_argument(
        "--no-color", action="store_true",
        help="Disable colored console output",
    )

    args = parser.parse_args()

    if not args.collect and not args.report:
        parser.print_help()
        print("\nError: specify --collect, --report, or both.")
        sys.exit(1)

    c = NO_COLOR if args.no_color else Color

    # Resolve output dir
    if args.output_dir is None:
        root = Path(__file__).parent.parent.resolve()
        output_dir = str(root / ".tmp" / "analytics")
    else:
        output_dir = args.output_dir

    # Resolve credential paths
    default_creds, default_token = get_default_paths()
    creds_path = args.credentials or default_creds
    token_path = default_token

    nfs_path = args.nfs_path

    print(f"\n{c.BOLD}Email Analytics Dashboard{c.RESET}")
    print(f"{c.DIM}{'─' * 40}{c.RESET}")

    # Authenticate (needed for --collect)
    service = None
    if args.collect:
        print(f"\n{c.CYAN}[1] Authenticating...{c.RESET}")
        service = authenticate(creds_path, token_path)
        print(f"  {c.GREEN}Authenticated as {get_user_email(service)}{c.RESET}")

    # Collect snapshot
    if args.collect:
        date_str = args.date or datetime.now().strftime("%Y-%m-%d")
        print(f"\n{c.CYAN}[2] Collecting snapshot for {date_str}...{c.RESET}")
        snapshot = collect_daily_snapshot(service, date_str, nfs_path, c)
        print(f"  {c.GREEN}Received: {snapshot['received_count']}, "
              f"Sent: {snapshot['sent_count']}, "
              f"Inbox: {snapshot['inbox_count']}, "
              f"Unread: {snapshot['unread_count']}{c.RESET}")

    # Generate report
    if args.report:
        step = "[3]" if args.collect else "[1]"
        print(f"\n{c.CYAN}{step} Generating {args.period} report...{c.RESET}")
        report = generate_report(args.period, nfs_path, c, output_dir)
        if not report:
            print(f"  {c.YELLOW}No data available for report.{c.RESET}")

    print(f"\n{c.BOLD}Done!{c.RESET}\n")


if __name__ == "__main__":
    main()
