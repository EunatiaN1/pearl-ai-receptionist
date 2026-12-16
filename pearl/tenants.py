"""Loads each business (tenant) from businesses/*.yaml. Tenants are fully isolated."""
import os
import re
from pathlib import Path
import yaml

BUSINESS_DIR = Path(__file__).resolve().parent.parent / "businesses"

RECOMMENDED_FIELDS = [
    "name", "industry", "description", "contact", "locations", "services",
    "opening_hours", "staff", "appointment_policy", "faqs", "escalation", "timezone",
]

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def _normalise_phone(n: str) -> str:
    return "".join(ch for ch in (n or "") if ch.isdigit() or ch == "+").replace("whatsapp:", "")


def _normalise_email(addr: str) -> str:
    s = (addr or "").strip()
    if "<" in s and ">" in s:
        s = s.split("<", 1)[1].split(">", 1)[0]
    return s.strip().lower()


def load_all() -> dict[str, dict]:
    tenants = {}
    BUSINESS_DIR.mkdir(parents=True, exist_ok=True)
    for f in sorted(BUSINESS_DIR.glob("*.yaml")):
        if f.name.startswith("_"):
            continue
        data = yaml.safe_load(f.read_text()) or {}
        data["id"] = data.get("id") or f.stem
        data["_missing_fields"] = [k for k in RECOMMENDED_FIELDS if not data.get(k)]
        tenants[data["id"]] = data
    return tenants


TENANTS = load_all()


def reload() -> dict[str, dict]:
    TENANTS.clear()
    TENANTS.update(load_all())
    return TENANTS


def get(business_id: str) -> dict | None:
    return TENANTS.get(business_id)


def by_phone_number(number: str) -> dict | None:
    """Route an inbound call/SMS/WhatsApp to the business that owns the dialled number."""
    target = _normalise_phone(number)
    if not target:
        return None
    for t in TENANTS.values():
        for n in t.get("phone_numbers", []) or []:
            if _normalise_phone(str(n)) == target:
                return t
    return None


def by_email(address: str) -> dict | None:
    """Route an inbound email to the business that owns the recipient email address."""
    target = _normalise_email(address)
    if not target:
        return None
    for t in TENANTS.values():
        candidates = []
        contact_email = (t.get("contact") or {}).get("email")
        if contact_email:
            candidates.append(contact_email)
        candidates.extend(t.get("inbound_emails") or [])
        for c in candidates:
            if _normalise_email(str(c)) == target:
                return t
    return None


def save_business(data: dict) -> dict:
    """Validate and save a business config to businesses/<id>.yaml, then reload."""
    bid = str(data.get("id") or "").strip().lower()
    if not SLUG_RE.match(bid):
        raise ValueError("Business id must be 2-63 lowercase letters, digits, or hyphens (e.g. 'acme-dental').")
    if not str(data.get("name") or "").strip():
        raise ValueError("Business name is required.")

    clean = {k: v for k, v in data.items() if not str(k).startswith("_")}
    clean["id"] = bid
    BUSINESS_DIR.mkdir(parents=True, exist_ok=True)
    target = BUSINESS_DIR / f"{bid}.yaml"
    target.write_text(yaml.safe_dump(clean, sort_keys=False, allow_unicode=True))
    reload()
    return TENANTS[bid]


def onboarding_report(business: dict) -> dict:
    esc = business.get("escalation") or {}
    return {
        "business_id": business.get("id"),
        "business": business.get("name"),
        "missing_fields": business.get("_missing_fields", []),
        "ready": not business.get("_missing_fields"),
        "channels": {
            "web_chat": True,
            "voice": bool(business.get("phone_numbers") and os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN")),
            "sms": bool(os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN") and (business.get("phone_numbers") or os.getenv("TWILIO_PHONE_NUMBER"))),
            "whatsapp": bool(os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN") and os.getenv("TWILIO_WHATSAPP_NUMBER")),
            "email": bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_USER") and os.getenv("SMTP_PASSWORD")),
            "live_transfer": bool(esc.get("transfer_number")),
            "staff_alerts": bool(esc.get("email") or esc.get("sms") or esc.get("whatsapp")),
            "gemini": bool(os.getenv("GEMINI_API_KEY")),
        },
    }
