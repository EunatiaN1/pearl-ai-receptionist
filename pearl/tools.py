"""Pearl's actions. Every executor is tenant-scoped and returns an honest success flag."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import notify, store

DECLARATIONS = [
    {"type": "function", "name": "check_availability",
     "description": "List free appointment slots on a given date (optionally for a service/staff member).",
     "parameters": {"type": "object", "properties": {
         "date": {"type": "string", "description": "YYYY-MM-DD"},
         "service": {"type": "string"}, "staff": {"type": "string"}}, "required": ["date"]}},
    {"type": "function", "name": "book_appointment",
     "description": "Book an appointment. Only call after the customer confirmed date, time, service and name.",
     "parameters": {"type": "object", "properties": {
         "customer_name": {"type": "string"}, "customer_phone": {"type": "string"},
         "customer_email": {"type": "string"}, "service": {"type": "string"}, "staff": {"type": "string"},
         "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM local business time"},
         "notes": {"type": "string"}}, "required": ["customer_name", "service", "start"]}},
    {"type": "function", "name": "find_appointments",
     "description": "Find a customer's upcoming appointments by phone or name.",
     "parameters": {"type": "object", "properties": {
         "customer_phone": {"type": "string"}, "customer_name": {"type": "string"}}}},
    {"type": "function", "name": "cancel_appointment",
     "description": "Cancel an appointment by its reference ID (confirm with the customer first).",
     "parameters": {"type": "object", "properties": {"appointment_id": {"type": "string"}},
                    "required": ["appointment_id"]}},
    {"type": "function", "name": "reschedule_appointment",
     "description": "Move an existing appointment to a new start time.",
     "parameters": {"type": "object", "properties": {
         "appointment_id": {"type": "string"}, "new_start": {"type": "string", "description": "YYYY-MM-DDTHH:MM"}},
         "required": ["appointment_id", "new_start"]}},
    {"type": "function", "name": "take_message",
     "description": "Record a message for a staff member or department and notify the business.",
     "parameters": {"type": "object", "properties": {
         "for_whom": {"type": "string"}, "caller_name": {"type": "string"},
         "caller_contact": {"type": "string"}, "message": {"type": "string"},
         "urgency": {"type": "string", "enum": ["low", "normal", "high"]}},
         "required": ["for_whom", "caller_name", "caller_contact", "message"]}},
    {"type": "function", "name": "escalate_to_human",
     "description": "Hand the matter to a human (complaints, legal/financial disputes, emergencies, "
                    "sensitive or unusual requests, or when the customer asks for a person).",
     "parameters": {"type": "object", "properties": {
         "reason": {"type": "string"}, "summary": {"type": "string"},
         "customer_contact": {"type": "string"},
         "priority": {"type": "string", "enum": ["normal", "high", "emergency"]}},
         "required": ["reason", "summary"]}},
    {"type": "function", "name": "send_confirmation",
     "description": "Send the customer a written confirmation/info by sms, whatsapp or email.",
     "parameters": {"type": "object", "properties": {
         "channel": {"type": "string", "enum": ["sms", "whatsapp", "email"]},
         "to": {"type": "string"}, "text": {"type": "string"}}, "required": ["channel", "to", "text"]}},
]

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _closed_reason(business: dict, day: datetime) -> str | None:
    """Check if the date is listed in closed_dates (holidays / closures)."""
    iso = day.date().isoformat()
    for entry in business.get("closed_dates") or []:
        if isinstance(entry, str) and entry == iso:
            return "The business is closed on that date."
        if isinstance(entry, dict) and str(entry.get("date")) == iso:
            reason = entry.get("reason")
            return f"The business is closed on that date ({reason})." if reason else "The business is closed on that date."
    return None


def _hours_for(business, day: datetime):
    """opening_hours like {'monday': '08:00-17:00', 'sunday': 'closed'}"""
    spec = str((business.get("opening_hours") or {}).get(DAYS[day.weekday()], "closed")).lower()
    if "-" not in spec:
        return None
    a, b = [s.strip() for s in spec.split("-")]
    return (datetime.combine(day.date(), datetime.strptime(a, "%H:%M").time()),
            datetime.combine(day.date(), datetime.strptime(b, "%H:%M").time()))


def _duration(business, service):
    for s in business.get("services", []) or []:
        if isinstance(s, dict) and service and s.get("name", "").lower() == str(service).lower():
            return int(s.get("duration_min", 30))
    return int((business.get("appointment_policy") or {}).get("default_duration_min", 30))


def _clashes(business: dict, start: datetime, mins: int, staff=None, ignore_id=None):
    bid = business["id"]
    end = start + timedelta(minutes=mins)
    capacity = max(1, int((business.get("appointment_policy") or {}).get("capacity", 1)))
    rows = store.query("SELECT * FROM appointments WHERE business_id=? AND status='booked' AND substr(start,1,10)=?",
                       (bid, start.date().isoformat()))
    overlapping = 0
    for r in rows:
        if r["id"] == ignore_id:
            continue
        if staff and r["staff"] and r["staff"].lower() != staff.lower():
            continue
        rs = datetime.fromisoformat(r["start"])
        if rs < end and start < rs + timedelta(minutes=r["duration_min"] or 30):
            if staff and r["staff"] and r["staff"].lower() == staff.lower():
                return True
            overlapping += 1
            if overlapping >= capacity:
                return True
    return False


def _valid_slot(business, start: datetime, mins: int, staff=None, ignore_id=None):
    policy = business.get("appointment_policy") or {}
    now = datetime.now(ZoneInfo(business.get("timezone", "UTC"))).replace(tzinfo=None)
    if start < now:
        return "That time is in the past."
    min_notice = int(policy.get("min_notice_min", 0) or 0)
    if min_notice and start < now + timedelta(minutes=min_notice):
        return f"Bookings require at least {min_notice} minutes' notice."
    max_days = int(policy.get("max_advance_days", 0) or 0)
    if max_days and start.date() > (now + timedelta(days=max_days)).date():
        return f"Bookings can only be made up to {max_days} days in advance."
    if closed := _closed_reason(business, start):
        return closed
    hrs = _hours_for(business, start)
    if not hrs:
        return "The business is closed that day."
    if start < hrs[0] or start + timedelta(minutes=mins) > hrs[1]:
        return f"Outside opening hours ({hrs[0]:%H:%M}-{hrs[1]:%H:%M})."
    if _clashes(business, start, mins, staff, ignore_id):
        return "That slot is already taken."
    return None


def execute(business: dict, name: str, args: dict, ctx: dict) -> dict:
    bid = business["id"]
    integ = business.get("integrations", {}) or {}
    try:
        if name == "check_availability":
            if not integ.get("appointments", True):
                return {"success": False, "error": "Appointment booking is not enabled for this business."}
            day = datetime.fromisoformat(args["date"])
            if closed := _closed_reason(business, day):
                return {"success": True, "date": args["date"], "slots": [], "note": closed}
            hrs = _hours_for(business, day)
            if not hrs:
                return {"success": True, "date": args["date"], "slots": [], "note": "Closed that day."}
            mins = _duration(business, args.get("service"))
            step = int((business.get("appointment_policy") or {}).get("slot_interval_min", 30))
            slots, t = [], hrs[0]
            while t + timedelta(minutes=mins) <= hrs[1]:
                if not _valid_slot(business, t, mins, args.get("staff")):
                    slots.append(t.strftime("%H:%M"))
                t += timedelta(minutes=step)
            return {"success": True, "date": args["date"], "duration_min": mins, "slots": slots}

        if name == "book_appointment":
            if not integ.get("appointments", True):
                return {"success": False, "error": "Appointment booking is not enabled for this business."}
            start = datetime.fromisoformat(args["start"])
            mins = _duration(business, args.get("service"))
            if err := _valid_slot(business, start, mins, args.get("staff")):
                return {"success": False, "error": err}
            phone = (args.get("customer_phone") or ctx.get("caller") or "").strip() or None
            ref = store.insert("appointments", {
                "business_id": bid, "customer_name": args["customer_name"].strip(), "customer_phone": phone,
                "customer_email": (args.get("customer_email") or "").strip() or None, "service": args["service"],
                "staff": args.get("staff"), "start": start.isoformat(timespec="minutes"),
                "duration_min": mins, "notes": args.get("notes")})
            notify.notify_staff(business, "New booking",
                                f"{args['customer_name']} ({phone or 'no phone'}) - {args['service']} on {start:%a %d %b %H:%M}. Ref {ref}")
            return {"success": True, "reference": ref, "start": start.isoformat(timespec="minutes"), "duration_min": mins}

        if name == "find_appointments":
            phone = (args.get("customer_phone") or ctx.get("caller") or "").strip()
            cname = (args.get("customer_name") or "").strip()
            clauses, params = [], [bid]
            if phone:
                clauses.append("customer_phone=?")
                params.append(phone)
            if cname:
                clauses.append("lower(customer_name)=lower(?)")
                params.append(cname)
            if not clauses:
                return {"success": False, "error": "Please provide a phone number or customer name to search."}
            rows = store.query(
                f"SELECT id,customer_name,service,staff,start,status FROM appointments "
                f"WHERE business_id=? AND status='booked' AND ({' OR '.join(clauses)}) ORDER BY start",
                tuple(params))
            return {"success": True, "appointments": rows}

        if name == "cancel_appointment":
            aid = args["appointment_id"].strip().upper()
            rows = store.query("SELECT * FROM appointments WHERE id=? AND business_id=? AND status='booked'", (aid, bid))
            if not rows:
                return {"success": False, "error": "No active appointment with that reference."}
            appt = rows[0]
            store.execute("UPDATE appointments SET status='cancelled' WHERE id=? AND business_id=?", (aid, bid))
            notify.notify_staff(business, "Booking cancelled", f"Ref {aid} ({appt.get('customer_name')}, {appt.get('start')})")
            result = {"success": True, "reference": aid}
            policy = business.get("appointment_policy") or {}
            notice_hrs = policy.get("cancellation_notice_hours")
            if notice_hrs is not None:
                now = datetime.now(ZoneInfo(business.get("timezone", "UTC"))).replace(tzinfo=None)
                if datetime.fromisoformat(appt["start"]) < now + timedelta(hours=float(notice_hrs)):
                    result["late_cancellation"] = True
                    if policy.get("cancellation"):
                        result["cancellation_policy"] = policy["cancellation"]
            return result

        if name == "reschedule_appointment":
            aid = args["appointment_id"].strip().upper()
            rows = store.query("SELECT * FROM appointments WHERE id=? AND business_id=? AND status='booked'", (aid, bid))
            if not rows:
                return {"success": False, "error": "No active appointment with that reference."}
            start = datetime.fromisoformat(args["new_start"])
            if err := _valid_slot(business, start, rows[0]["duration_min"], rows[0]["staff"], ignore_id=aid):
                return {"success": False, "error": err}
            store.execute("UPDATE appointments SET start=?, reminder_sent=0 WHERE id=?",
                          (start.isoformat(timespec="minutes"), aid))
            notify.notify_staff(business, "Booking moved", f"Ref {aid} now {start:%a %d %b %H:%M}")
            return {"success": True, "reference": aid, "new_start": start.isoformat(timespec="minutes")}

        if name == "take_message":
            ref = store.insert("messages", {"business_id": bid, "for_whom": args["for_whom"],
                                            "caller_name": args["caller_name"], "caller_contact": args["caller_contact"],
                                            "message": args["message"], "urgency": args.get("urgency", "normal")})
            sent = notify.notify_staff(business, f"Message for {args['for_whom']}",
                                       f"From {args['caller_name']} ({args['caller_contact']}): {args['message']}")
            return {"success": True, "reference": ref, "recorded": True, "staff_notified": sent["success"]}

        if name == "escalate_to_human":
            ref = store.insert("escalations", {"business_id": bid, "reason": args["reason"], "summary": args["summary"],
                                               "customer_contact": args.get("customer_contact") or ctx.get("caller"),
                                               "priority": args.get("priority", "normal")})
            sent = notify.notify_staff(business, f"ESCALATION ({args.get('priority', 'normal')})",
                                       f"{args['reason']}: {args['summary']} | contact: {args.get('customer_contact') or ctx.get('caller')}")
            transfer = (business.get("escalation") or {}).get("transfer_number")
            if ctx.get("channel") == "voice" and transfer:
                ctx["transfer_to"] = transfer  # the voice webhook will dial this number
            return {"success": True, "reference": ref, "staff_notified": sent["success"],
                    "live_transfer": bool(ctx.get("transfer_to"))}

        if name == "send_confirmation":
            ch = args["channel"]
            if ch == "sms":
                from_num = (business.get("phone_numbers") or [None])[0]
                return notify.send_sms(args["to"], args["text"], from_number=from_num)
            if ch == "whatsapp":
                return notify.send_whatsapp(args["to"], args["text"])
            reply_to = (business.get("contact") or {}).get("email")
            return notify.send_email(args["to"], f"{business.get('name')} - confirmation", args["text"], reply_to=reply_to)

        return {"success": False, "error": f"Unknown tool {name}"}
    except Exception as e:
        return {"success": False, "error": str(e)}
