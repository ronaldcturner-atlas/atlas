"""Approved notification copy captured with each durable event."""
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo


def person(physician):
    return physician.display_name or physician.user.get_full_name() or physician.user.username


def shift_snapshot(instance):
    return {
        "facility": instance.facility.name,
        "start": instance.start_datetime.isoformat(),
        "end": instance.end_datetime.isoformat(),
        "timezone": instance.facility.timezone,
        "date": instance.date.isoformat(),
        "instance": instance.pk,
        "domain": instance.schedule_version.domain_id,
    }


def date_label(value):
    return f"{value:%A}, {value:%B} {value.day}, {value.year}"


def time_label(value):
    return value.strftime("%I:%M %p").lstrip("0")


def zone_label(zone, value):
    return {
        "America/New_York": "Eastern", "America/Chicago": "Central",
        "America/Denver": "Mountain", "America/Los_Angeles": "Pacific",
    }.get(zone, value.tzname())


def shift_text(row):
    start = datetime.fromisoformat(row["start"]).astimezone(ZoneInfo(row["timezone"]))
    end = datetime.fromisoformat(row["end"]).astimezone(ZoneInfo(row["timezone"]))
    ending = time_label(end) if start.date() == end.date() else f"{date_label(end)} · {time_label(end)}"
    return f'{date_label(start)} · {time_label(start)}–{ending} {zone_label(row["timezone"], start)}\n{row["facility"]}'


def schedule_path(row):
    return "/?" + urlencode({
        "date": row.get("date") or row["start"][:10],
        "domain": row["domain"], "shift": row["instance"], "schedule": "mine",
    })


def content(subject, paragraphs, button, path, instruction="To respond or take action, open {product} using the link below."):
    return {"subject": subject, "body": "\n\n".join(paragraphs),
            "button": button, "path": path, "instruction": instruction}


def trade_content(trade):
    target = shift_snapshot(trade.open_shift_instance or trade.offered_assignment.shift_instance)
    offered = shift_snapshot(trade.requested_assignment.shift_instance) if trade.requested_assignment_id else None
    requester = person(trade.requester)
    owner = person(trade.recipient) if trade.recipient_id else None
    pickup = trade.trade_type == "PICKUP"
    path = f"/?trade_requests=open&trade_id={trade.pk}"
    target_text = shift_text(target)
    offered_text = shift_text(offered) if offered else ""
    review_instruction = "To review the outcome, open {product} using the link below."
    if trade.status == "PENDING_RECIPIENT":
        item = content("Trade proposed for your shift", [
            f"{requester} proposed a trade for your shift.",
            "Your shift\n" + target_text,
            f"Shift offered by {requester}\n" + offered_text,
            "Your assignment is unchanged. To accept or decline the proposal, open {product} and select Trade requests.",
        ], "Open {product}", path)
        return {str(trade.recipient.user_id): item}
    if trade.status == "PENDING_SCHEDULER":
        if pickup:
            intro = (f"{requester} requested to pick up a shift posted by {owner}. This pickup requires scheduler approval."
                     if owner else f"{requester} requested to pick up an open shift. This pickup requires scheduler approval.")
            paragraphs = [intro, "Shift requested\n" + target_text,
                          "Currently assigned to\n" + owner if owner else "This shift is open and unassigned.",
                          "Proposed new assignee\n" + requester]
            if owner:
                paragraphs.append("The current assignment remains in effect pending your decision.")
        else:
            paragraphs = [
                f"{requester} and {owner} have agreed to a trade that requires scheduler approval.",
                f"{owner}'s current shift\n" + target_text,
                f"{requester}'s current shift\n" + offered_text,
                "If approved, each physician will take the other's shift. Current assignments remain in effect pending your decision.",
            ]
        paragraphs.append("Open {product} to review and approve or deny this request.")
        return content(
            "Shift pickup awaiting your approval" if pickup else "Trade awaiting your approval",
            paragraphs, "Review pickup" if pickup else "Review trade",
            f"/schedule-blocks/{target_block_id(trade)}/approvals?trade_id={trade.pk}")
    if trade.status == "APPROVED":
        incoming = content("Pickup approved — shift added to your schedule" if pickup else "Trade approved — your assignment has changed", [
            (f"Your request to pick up {owner}'s shift has been approved." if owner else "Your request to pick up this open shift has been approved.")
            if pickup else f"Your trade with {owner} has been approved.",
            "You are now assigned to\n" + target_text,
            *([] if pickup else ["You are no longer assigned to\n" + offered_text]),
            "Your published schedule has been updated.",
        ], "View your schedule", schedule_path(target), "To view your assignment, open {product} using the link below.")
        result = {str(trade.requester.user_id): incoming}
        if owner:
            result[str(trade.recipient.user_id)] = content(
                "Pickup approved — shift removed from your schedule" if pickup else "Trade approved — your assignment has changed", [
                    f"{requester}'s request to pick up your shift has been approved." if pickup else f"Your trade with {requester} has been approved.",
                    *([] if pickup else ["You are now assigned to\n" + offered_text]),
                    "You are no longer assigned to\n" + target_text,
                    f"{requester} is now assigned to this shift. Your published schedule has been updated." if pickup else "Your published schedule has been updated.",
                ], "View your schedule", schedule_path(offered or target),
                "To view your schedule, open {product} using the link below." if pickup else "To view your assignment, open {product} using the link below.")
        return result
    if pickup:
        paragraphs = [f"The scheduler denied {requester}'s request to pick up the following shift.",
                      "Shift requested\n" + target_text,
                      f"{owner} remains assigned to this shift." if owner else "This shift remains open and unassigned."]
        item = content("Shift pickup denied by the scheduler", paragraphs, "View pickup request", path, review_instruction)
    elif trade.reviewed_at:
        item = content("Trade denied by the scheduler", [
            f"The scheduler denied the proposed trade between {requester} and {owner}.",
            f"{owner} remains assigned to\n" + target_text,
            f"{requester} remains assigned to\n" + offered_text,
        ], "View trade request", path, review_instruction)
    else:
        item = content("Your trade proposal was declined", [
            f"{owner} declined your trade proposal.",
            "Shift you requested\n" + target_text, "Shift you offered\n" + offered_text,
            "Your current assignment remains in effect.",
        ], "View trade request", path, review_instruction)
    return item


def target_block_id(trade):
    instance = trade.open_shift_instance or trade.offered_assignment.shift_instance
    return instance.schedule_block_id


def assignment_content(before, after, recipients, urgent):
    result = {}
    for user_id in recipients:
        previous = [row for row in before.values() if row["user"] == user_id and row not in after.values()]
        current = [row for row in after.values() if row["user"] == user_id and row not in before.values()]
        if not previous and not current:
            continue
        same_shift = len(previous) == len(current) == 1 and previous[0]["instance"] == current[0]["instance"]
        time_changed = same_shift and (previous[0]["start"], previous[0]["end"]) != (current[0]["start"], current[0]["end"])
        if same_shift:
            subject = "Your published shift time has changed" if time_changed else "Your published assignment has changed"
        else:
            subject = "Published assignment changed — shift added" if current and not previous else (
                "Published assignment changed — shift removed" if previous and not current else "Your published assignment has changed")
        paragraphs = ["The scheduler marked this shift change as Urgent. Please review your updated assignment promptly."
                      if urgent else "The scheduler changed an assignment on your published schedule."]
        for row in current:
            paragraphs.append(("Your updated assignment" if same_shift else "You are now assigned to") + "\n" + shift_text(row))
        for row in previous:
            paragraphs.append(("Previous shift time" if time_changed else "Previous assignment" if same_shift else "You are no longer assigned to") + "\n" + shift_text(row))
        if previous and not current:
            incoming = [row for row in after.values() if row["instance"] in {old["instance"] for old in previous}]
            if len(incoming) == 1:
                paragraphs.append(incoming[0]["name"] + " is now assigned to this shift. Your published schedule has been updated.")
            else:
                paragraphs.append("Your published schedule has been updated.")
        else:
            paragraphs.append("Your published schedule has been updated.")
        result[str(user_id)] = content(subject, paragraphs, "View your updated shift" if urgent else "View your schedule",
            schedule_path((current or previous)[0]), "To review your assignment, open {product} using the link below."
            if current else "To review your schedule, open {product} using the link below.")
    return result


def window_content(block, deadline, zone, days=None):
    period = block.start_date.strftime("%B %Y") if (block.start_date.year, block.start_date.month) == (block.end_date.year, block.end_date.month) else block.generated_name
    if days is None:
        subject = f"Schedule requests are open — {period}"
        intro = f"Schedule requests are now open for the {period} Schedule Block."
        action = "Open {product} to enter or review your schedule requests before the deadline."
    else:
        when = "in 3 days" if days == 3 else "tomorrow"
        subject = f"Schedule requests close {when} — {period}"
        intro = f"Schedule requests for the {period} Schedule Block close {when}."
        action = ("Open {product} to enter or review your schedule requests before the deadline." if days == 3
                  else "Please enter or review your schedule requests before the deadline.")
        action += " If you have already entered requests, you can review them and make any permitted changes while the window is open."
    period_dates = f"{block.start_date:%B} {block.start_date.day}–{block.end_date.day}, {block.start_date.year}" if (block.start_date.year, block.start_date.month) == (block.end_date.year, block.end_date.month) else f"{block.start_date:%B} {block.start_date.day}, {block.start_date.year}–{block.end_date:%B} {block.end_date.day}, {block.end_date.year}"
    return content(subject, [intro, f"Schedule period\n{period_dates}\n{block.domain.region.name} · {block.domain.name}",
        f"Request deadline\n{date_label(deadline)} · {time_label(deadline)} {zone_label(str(zone), deadline)}", action],
        "Open schedule requests", f"/schedule-blocks/{block.pk}/requests",
        "To enter or review your requests, open {product} using the link below.")
