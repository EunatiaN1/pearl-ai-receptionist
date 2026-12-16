"""Automated appointment reminders. Marks reminder_sent=1 ONLY if delivery succeeds."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import notify, store, tenants


def _format_reminder(business: dict, appt: dict) -> str:
    start = datetime.fromisoformat(appt["start"])
    when = start.strftime("%A %d %B at %H:%M")
    staff = f" with {appt['staff']}" if appt.get("staff") else ""
    return (
        f"Hi {appt.get('customer_name') or 'there'}, this is a reminder from {business['name']} "
        f"for your {appt.get('service', 'appointment')}{staff} on {when} (Ref: {appt['id']}). "
        f"Reply if you need to reschedule or cancel."
    )


def send_due_reminders(business: dict, window_hours: float | None = None) -> dict:
    """Find upcoming booked appointments within window_hours and send reminders."""
    policy = business.get("appointment_policy") or {}
    hours = float(window_hours if window_hours is not None else policy.get("reminder_hours", 24))
    tz = ZoneInfo(business.get("timezone", "UTC"))
    now = datetime.now(tz).replace(tzinfo=None)
    cutoff = now + timedelta(hours=hours)

    rows = store.query(
        "SELECT * FROM appointments WHERE business_id=? AND status='booked' AND COALESCE(reminder_sent, 0)=0 ORDER BY start",
        (business["id"],),
    )

    from_num = (business.get("phone_numbers") or [None])[0]
    reply_to = (business.get("contact") or {}).get("email")
    sent, failed, details = 0, 0, []

    for appt in rows:
        try:
            start = datetime.fromisoformat(appt["start"])
        except ValueError:
            continue
        if not (now <= start <= cutoff):
            continue

        text = _format_reminder(business, appt)
        res = {"success": False, "error": "No customer contact details on file"}
        channel_used = None

        if appt.get("customer_phone"):
            res = notify.send_sms(appt["customer_phone"], text, from_number=from_num)
            channel_used = "sms"
        if not res.get("success") and appt.get("customer_email"):
            res = notify.send_email(
                appt["customer_email"],
                f"Appointment reminder - {business['name']}",
                text,
                reply_to=reply_to,
            )
            channel_used = "email"

        if res.get("success"):
            store.execute("UPDATE appointments SET reminder_sent=1 WHERE id=? AND business_id=?",
                          (appt["id"], business["id"]))
            sent += 1
        else:
            failed += 1

        details.append({
            "appointment_id": appt["id"],
            "customer_name": appt.get("customer_name"),
            "start": appt["start"],
            "channel": channel_used,
            "success": bool(res.get("success")),
            "error": res.get("error"),
        })

    return {"business_id": business["id"], "window_hours": hours, "checked": len(details),
            "sent": sent, "failed": failed, "details": details}


def run_all(window_hours: float | None = None) -> list[dict]:
    return [send_due_reminders(biz, window_hours=window_hours) for biz in tenants.TENANTS.values()]
