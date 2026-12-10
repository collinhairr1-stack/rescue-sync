from datetime import datetime, timezone
import email
from email.header import decode_header
import imaplib
import io
import json
import os
import re
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from pypdf import PdfReader

IMAP_HOST = os.environ.get("URGENCY_IMAP_HOST", "imap.gmail.com")
IMAP_USER = os.environ.get("URGENCY_EMAIL_USER")
IMAP_PASS = os.environ.get("URGENCY_EMAIL_APP_PASSWORD")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

DATE_PATTERNS = [
    r"(?:deadline|euthanasia|euth|kill\s*date|urgent\s*by|must\s*exit\s*by|pull\s*by|by)[:\s-]*(\d{1,2}/\d{1,2}(?:/\d{2,4})?)",
    r"(?:deadline|euthanasia|euth|kill\s*date|urgent\s*by|must\s*exit\s*by|pull\s*by|by)[:\s-]*([A-Za-z]{3,9}\s+\d{1,2}(?:,?\s*\d{4})?)",
    r"\b(\d{4}-\d{2}-\d{2})\b",
]

ID_PATTERNS = [
    r"\b(A\d{5,9})\b",
    r"(?:ID|Animal\s*#|Intake\s*#)[:\s#-]*([A-Z0-9-]{4,15})",
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")
STREET_RE = re.compile(
    r"\b\d{2,6}\s+[A-Za-z0-9.'-]+(?:\s+[A-Za-z0-9.'-]+){0,4}\s+"
    r"(?:St|Street|Rd|Road|Ave|Avenue|Blvd|Boulevard|Dr|Drive|Ln|Lane|Way|Ct|Court|Pkwy|Parkway)\b.*",
    flags=re.IGNORECASE,
)


def decode_mime_str(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for raw, charset in parts:
        if isinstance(raw, bytes):
            decoded.append(raw.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(raw)
    return "".join(decoded)


def extract_pdf_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def parse_deadline(text: str, now: datetime) -> tuple[datetime | None, str | None]:
    for pattern in DATE_PATTERNS:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        raw_date = match.group(1).strip().rstrip(".,;")
        start_idx = max(0, match.start() - 25)
        end_idx = min(len(text), match.end() + 45)
        snippet = " ".join(text[start_idx:end_idx].split())

        for fmt in (
            "%Y-%m-%d",
            "%m/%d/%Y",
            "%m/%d/%y",
            "%B %d, %Y",
            "%B %d %Y",
            "%b %d, %Y",
            "%b %d %Y",
        ):
            try:
                return datetime.strptime(raw_date, fmt).replace(tzinfo=timezone.utc), snippet
            except ValueError:
                pass

        for fmt in ("%m/%d", "%B %d", "%b %d"):
            try:
                dt = datetime.strptime(raw_date, fmt).replace(year=now.year, tzinfo=timezone.utc)
                if (now - dt).days > 180:
                    dt = dt.replace(year=now.year + 1)
                return dt, snippet
            except ValueError:
                pass
    return None, None


def extract_reason(text: str) -> str:
    lowered = text.lower()
    for keyword, label in [
        ("heartworm", "Medical - Heartworm"),
        ("medical", "Medical Urgency"),
        ("kennel stress", "Behavioral / Kennel Stress"),
        ("behavior", "Behavioral / Kennel Stress"),
        ("space", "Shelter Space / Capacity"),
        ("capacity", "Shelter Space / Capacity"),
        ("euthanasia list", "Shelter Euthanasia List"),
        ("code red", "Code Red / Urgent Pull"),
    ]:
        if keyword in lowered:
            return label
    return "Urgent Shelter Alert"


def extract_hold_status(text: str) -> str:
    lowered = text.lower()
    if any(k in lowered for k in ("hold placed", "rescue hold", "tag placed", "committed")):
        return "Rescue Hold / Tag Mentioned"
    if any(k in lowered for k in ("foster needed", "needs foster", "foster offer")):
        return "Needs Foster / Rescue"
    if any(k in lowered for k in ("transport", "out of state", "out-of-state")):
        return "Needs Transport / Rescue"
    return "Urgent - Needs Rescue Pull"


def extract_shelter_and_contact(text: str) -> dict[str, str | None]:
    county_match = re.search(
        r"\b([A-Za-z][A-Za-z\s.'-]{1,30}?)\s+County\b", text, flags=re.IGNORECASE
    )
    county = f"{county_match.group(1).strip().title()} County" if county_match else None

    street_match = STREET_RE.search(text)
    address = " ".join(street_match.group(0).split())[:180] if street_match else None

    emails = list(dict.fromkeys(EMAIL_RE.findall(text)))
    phones = list(dict.fromkeys(" ".join(p.split()) for p in PHONE_RE.findall(text)))
    rescue_links = list(
        dict.fromkeys(
            re.findall(
                r"https?://[^\s<>)\]]*(?:rescue|placement|hold|euth|shelter)[^\s<>)\]]*",
                text,
                flags=re.IGNORECASE,
            )
        )
    )

    contact_parts: list[str] = []
    if emails:
        contact_parts.append("Email: " + ", ".join(emails[:3]))
    if phones:
        contact_parts.append("Phone: " + ", ".join(phones[:3]))
    if rescue_links:
        contact_parts.append("Link: " + rescue_links[0])

    return {
        "shelter_county": county,
        "shelter_address": address,
        "shelter_contact": " | ".join(contact_parts) if contact_parts else None,
    }


def extract_urgency_notes(block: str) -> str | None:
    interesting_lines: list[str] = []
    for line in block.splitlines():
        cleaned = " ".join(line.split())
        if not cleaned:
            continue
        if re.search(
            r"\b(medical|heartworm|uri|parvo|injured|injury|behavior|kennel|stress|space|capacity|foster|rescue|deadline|euth|pull|hold)\b",
            cleaned,
            flags=re.IGNORECASE,
        ):
            interesting_lines.append(cleaned)
    if not interesting_lines:
        return None
    return " • ".join(interesting_lines[:4])[:500]


def extract_candidates(
    text: str,
    now: datetime,
    source_ref: str,
) -> list[dict[str, Any]]:
    doc_deadline, doc_deadline_note = parse_deadline(text, now)
    if not doc_deadline:
        return []

    shared_meta = extract_shelter_and_contact(text)
    shared_reason = extract_reason(text)
    shared_hold = extract_hold_status(text)

    blocks = re.split(r"\n{2,}|\r\n\r\n", text)
    candidates: list[dict[str, Any]] = []

    for block in blocks:
        block_deadline, block_deadline_note = parse_deadline(block, now)
        deadline = block_deadline or doc_deadline
        deadline_note = block_deadline_note or doc_deadline_note

        animal_ids: list[str] = []
        for pat in ID_PATTERNS:
            animal_ids.extend(re.findall(pat, block, flags=re.IGNORECASE))

        name_match = re.search(
            r"(?:Name|Dog|Cat|Pet)[:\s-]+([A-Z][A-Za-z0-9' -]{1,30})",
            block,
        )
        animal_name = name_match.group(1).strip() if name_match else None

        if animal_ids or animal_name:
            block_loc = extract_shelter_and_contact(block)
            candidates.append(
                {
                    "animal_ids": list(dict.fromkeys(i.upper() for i in animal_ids)),
                    "name": animal_name,
                    "kill_date": deadline.isoformat(),
                    "days_to_euthanasia": (deadline - now).days,
                    "kill_reason": extract_reason(block) if block_deadline else shared_reason,
                    "rescue_deadline_notes": deadline_note,
                    "shelter_county": block_loc["shelter_county"] or shared_meta["shelter_county"],
                    "shelter_address": block_loc["shelter_address"] or shared_meta["shelter_address"],
                    "shelter_contact": block_loc["shelter_contact"] or shared_meta["shelter_contact"],
                    "hold_status": extract_hold_status(block)
                    if "hold" in block.lower() or "foster" in block.lower()
                    else shared_hold,
                    "urgency_notes": extract_urgency_notes(block),
                    "source_alert_ref": source_ref[:250],
                }
            )

    return candidates


def supabase_get(query_params: dict[str, str]) -> list[dict[str, Any]]:
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/animals?{urlencode(query_params)}"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Accept": "application/json",
    }
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def supabase_patch(animal_row_id: int, updates: dict[str, Any]) -> None:
    clean_updates = {k: v for k, v in updates.items() if v is not None}
    if not clean_updates:
        return
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/animals?id=eq.{animal_row_id}"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    req = Request(
        url,
        data=json.dumps(clean_updates).encode("utf-8"),
        headers=headers,
        method="PATCH",
    )
    try:
        with urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"PATCH failed with HTTP {resp.status}")
    except HTTPError as err:
        print(f"Supabase PATCH error: {err.read().decode('utf-8', errors='replace')}")
        raise


def match_and_update(candidate: dict[str, Any]) -> int:
    matches: list[dict[str, Any]] = []

    for ext_id in candidate["animal_ids"]:
        rows = supabase_get(
            {
                "select": "id,name,external_id,shelter_name",
                "state": "eq.NC",
                "or": f"(external_id.eq.{quote(ext_id)},name.ilike.{quote(ext_id)})",
            }
        )
        matches.extend(rows)

    if not matches and candidate.get("name"):
        rows = supabase_get(
            {
                "select": "id,name,external_id,shelter_name",
                "state": "eq.NC",
                "name": f"ilike.{candidate['name']}",
            }
        )
        if len(rows) == 1:
            matches.extend(rows)

    patch_fields = {
        "kill_date": candidate["kill_date"],
        "days_to_euthanasia": candidate["days_to_euthanasia"],
        "kill_reason": candidate["kill_reason"],
        "rescue_deadline_notes": candidate["rescue_deadline_notes"],
        "shelter_county": candidate["shelter_county"],
        "shelter_address": candidate["shelter_address"],
        "shelter_contact": candidate["shelter_contact"],
        "hold_status": candidate["hold_status"],
        "urgency_notes": candidate["urgency_notes"],
        "source_alert_ref": candidate["source_alert_ref"],
    }

    updated = 0
    seen_ids: set[int] = set()
    for row in matches:
        row_id = row["id"]
        if row_id in seen_ids:
            continue
        seen_ids.add(row_id)
        supabase_patch(row_id, patch_fields)
        print(
            f"Updated id={row_id} ({row.get('name')} @ {row.get('shelter_name')}): "
            f"kill_date={candidate['kill_date']}, county={candidate['shelter_county']}, hold={candidate['hold_status']}"
        )
        updated += 1
    return updated


def process_inbox() -> int:
    if not all([IMAP_USER, IMAP_PASS, SUPABASE_URL, SUPABASE_KEY]):
        raise RuntimeError(
            "Set URGENCY_EMAIL_USER, URGENCY_EMAIL_APP_PASSWORD, SUPABASE_URL, and SUPABASE_SERVICE_ROLE_KEY."
        )

    now = datetime.now(timezone.utc)
    total_updated = 0

    with imaplib.IMAP4_SSL(IMAP_HOST) as mail:
        mail.login(IMAP_USER, IMAP_PASS)
        mail.select("INBOX")
        status, msg_nums = mail.search(None, "UNSEEN")
        if status != "OK" or not msg_nums[0]:
            print("No unread urgency emails found.")
            return 0

        for num in msg_nums[0].split():
            _, msg_data = mail.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])
            subject = decode_mime_str(msg.get("Subject")) or "(No Subject)"
            chunks = [subject]
            source_label = f"Email: {subject}"

            for part in msg.walk():
                content_type = part.get_content_type()
                filename = decode_mime_str(part.get_filename())
                payload = part.get_payload(decode=True)
                if not payload:
                    continue

                if content_type == "text/plain":
                    chunks.append(
                        payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    )
                elif content_type == "application/pdf" or filename.lower().endswith(".pdf"):
                    print(f"Extracting PDF attachment: {filename}")
                    source_label = f"PDF ({filename}) / {subject}"
                    chunks.append(extract_pdf_text(payload))

            full_text = "\n\n".join(c for c in chunks if c)
            candidates = extract_candidates(full_text, now, source_ref=source_label)
            print(f"Message '{subject}': found {len(candidates)} urgency candidate(s).")

            for cand in candidates:
                total_updated += match_and_update(cand)

    return total_updated


if __name__ == "__main__":
    updated_count = process_inbox()
    print(f"Urgency parse complete. Updated {updated_count} animal rows.")
