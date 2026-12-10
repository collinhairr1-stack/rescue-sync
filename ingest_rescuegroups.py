from datetime import datetime, timezone
import json
import os
import re
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://api.rescuegroups.org/v5"
SEARCH_PATH = "/public/animals/search/"


def parse_iso_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def compute_days_metrics(attrs: dict[str, Any], now: datetime) -> dict[str, int | None]:
    intake_dt = (
        parse_iso_date(attrs.get("foundDate"))
        or parse_iso_date(attrs.get("availableDate"))
        or parse_iso_date(attrs.get("createdDate"))
    )
    days_in_shelter = (
        max(0, (now - intake_dt).days) if intake_dt is not None else None
    )
    euthanasia_dt = parse_iso_date(attrs.get("killDate"))
    days_to_euthanasia = (
        (euthanasia_dt - now).days if euthanasia_dt is not None else None
    )
    return {
        "days_in_shelter": days_in_shelter,
        "days_to_euthanasia": days_to_euthanasia,
    }


def index_included(
    included_items: list[dict[str, Any]] | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for item in included_items or []:
        item_type = item.get("type")
        item_id = item.get("id")
        if item_type and item_id:
            lookup[(item_type, str(item_id))] = item.get("attributes", {})
    return lookup


def resolve_relationships(
    relationships: dict[str, Any] | None,
    included_map: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    resolved: dict[str, list[dict[str, Any]]] = {}
    for rel_name, rel_obj in (relationships or {}).items():
        data = rel_obj.get("data")
        items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        matched = []
        for ref in items:
            ref_type = ref.get("type")
            ref_id = ref.get("id")
            if ref_type and ref_id and (ref_type, str(ref_id)) in included_map:
                matched.append(included_map[(ref_type, str(ref_id))])
        resolved[rel_name] = matched
    return resolved


def extract_shelter_address(loc: dict[str, Any], org: dict[str, Any]) -> str | None:
    for candidate in (
        loc.get("street"),
        loc.get("address"),
        org.get("street"),
        org.get("address"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            parts = [candidate.strip()]
            city = loc.get("city") or org.get("city")
            state = loc.get("state") or org.get("state")
            postal = loc.get("postalcode") or org.get("postalcode")
            tail = ", ".join(p for p in [city, state] if p)
            if postal:
                tail = f"{tail} {postal}".strip()
            if tail:
                parts.append(tail)
            return ", ".join(parts)
    return None


def extract_shelter_contact(org: dict[str, Any], loc: dict[str, Any]) -> str | None:
    contacts: list[str] = []
    for key in ("email", "rescueEmail", "phone", "rescuePhone", "website", "facebookUrl"):
        val = org.get(key) or loc.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in contacts:
            contacts.append(val.strip())
    return " | ".join(contacts) if contacts else None


def infer_county(shelter_name: str | None, city_state: str | None) -> str | None:
    combined = f"{shelter_name or ''} {city_state or ''}"
    match = re.search(r"\b([A-Za-z][A-Za-z\s.'-]{1,30}?)\s+County\b", combined, flags=re.IGNORECASE)
    if match:
        return f"{match.group(1).strip().title()} County"
    return None


def normalize_animal(
    animal: dict[str, Any],
    included_map: dict[tuple[str, str], dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    attrs = animal.get("attributes", {})
    rels = resolve_relationships(animal.get("relationships"), included_map)
    metrics = compute_days_metrics(attrs, now)

    species_names = [
        s.get("singular") or s.get("name")
        for s in rels.get("species", [])
        if s.get("singular") or s.get("name")
    ]
    breed_names = [
        b.get("breedName") or b.get("name")
        for b in rels.get("breeds", [])
        if b.get("breedName") or b.get("name")
    ]
    locations = rels.get("locations", [])
    orgs = rels.get("orgs", [])
    pictures = rels.get("pictures", [])

    primary_loc = locations[0] if locations else {}
    primary_org = orgs[0] if orgs else {}

    photo_urls = [
        pic.get("large", {}).get("url")
        or pic.get("original", {}).get("url")
        or pic.get("url")
        for pic in pictures
    ]
    photo_urls = [u for u in photo_urls if u]

    city_state = primary_loc.get("citystate") or attrs.get("locationCitystate")
    shelter_name = primary_org.get("name")

    raw_record: dict[str, Any] = {
        "source": "rescuegroups",
        "external_id": str(animal.get("id")),
        "name": attrs.get("name"),
        "species": ", ".join(species_names) if species_names else None,
        "breeds": ", ".join(breed_names) if breed_names else None,
        "age_group": attrs.get("ageGroup"),
        "sex": attrs.get("sex"),
        "postal_code": primary_loc.get("postalcode") or attrs.get("locationPostalcode"),
        "city_state": city_state,
        "state": primary_loc.get("state") or attrs.get("locationState"),
        "shelter_name": shelter_name,
        "shelter_county": infer_county(shelter_name, city_state),
        "shelter_address": extract_shelter_address(primary_loc, primary_org),
        "shelter_contact": extract_shelter_contact(primary_org, primary_loc),
        "found_date": attrs.get("foundDate"),
        "created_date": attrs.get("createdDate"),
        "kill_date": attrs.get("killDate"),
        "kill_reason": attrs.get("killReason"),
        "days_in_shelter": metrics["days_in_shelter"],
        "days_to_euthanasia": metrics["days_to_euthanasia"],
        "photo_url": photo_urls[0] if photo_urls else None,
        "photo_urls": photo_urls,
        "url": attrs.get("url"),
    }

    # Drop None values so repulls never wipe existing triage/urgency data with NULL
    return {k: v for k, v in raw_record.items() if v is not None}


def make_uniform_batch(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    all_keys: list[str] = []
    seen: set[str] = set()
    for rec in records:
        for k in rec.keys():
            if k not in seen:
                seen.add(k)
                all_keys.append(k)
    return [{k: rec.get(k) for k in all_keys} for rec in records]


def build_search_payload(states: list[str] | None = None) -> dict[str, Any]:
    filters: list[dict[str, Any]] = [
        {
            "fieldName": "statuses.name",
            "operation": "equal",
            "criteria": ["Available"],
        },
        {
            "fieldName": "species.singular",
            "operation": "equal",
            "criteria": ["Dog", "Cat"],
        },
    ]

    if states:
        filters.append(
            {
                "fieldName": "locations.state",
                "operation": "equal",
                "criteria": states,
            }
        )
        filter_processing = "1 AND 2 AND 3"
    else:
        filter_processing = "1 AND 2"

    return {
        "data": {
            "filters": filters,
            "filterProcessing": filter_processing,
        }
    }


def fetch_page(
    api_key: str,
    limit: int = 250,
    page: int = 1,
    states: list[str] | None = None,
) -> dict[str, Any]:
    query_str = urlencode(
        {
            "limit": limit,
            "page": page,
            "include": "species,breeds,locations,orgs,pictures,statuses",
        }
    )
    url = f"{BASE_URL}{SEARCH_PATH}?{query_str}"
    body = json.dumps(build_search_payload(states=states)).encode("utf-8")
    headers = {
        "Authorization": api_key,
        "Content-Type": "application/vnd.api+json",
        "Accept": "application/vnd.api+json",
    }
    req = Request(url, data=body, headers=headers, method="POST")
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upsert_to_supabase(
    records: list[dict[str, Any]],
    supabase_url: str,
    service_key: str,
    batch_size: int = 200,
) -> None:
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/animals?on_conflict=source,external_id"
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    for i in range(0, len(records), batch_size):
        batch = make_uniform_batch(records[i : i + batch_size])
        payload = json.dumps(batch).encode("utf-8")
        req = Request(endpoint, data=payload, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=30) as resp:
                if resp.status not in (200, 201, 204):
                    raise RuntimeError(f"Supabase upsert failed with HTTP {resp.status}")
        except HTTPError as err:
            error_body = err.read().decode("utf-8", errors="replace")
            print(f"Supabase error response: {error_body}")
            if batch:
                print(f"Sample record keys: {list(batch[0].keys())}")
                print(f"Sample record: {json.dumps(batch[0], default=str)}")
            raise


def run_sync(
    rg_api_key: str,
    supabase_url: str,
    supabase_service_key: str,
    limit: int = 250,
    max_pages: int = 40,
    states: list[str] | None = None,
) -> int:
    now = datetime.now(timezone.utc)
    total_synced = 0

    for page in range(1, max_pages + 1):
        payload = fetch_page(
            api_key=rg_api_key,
            limit=limit,
            page=page,
            states=states,
        )
        meta = payload.get("meta") or {}
        if page == 1:
            print(f"RescueGroups meta: {json.dumps(meta)}")

        data = payload.get("data") or []
        if not data:
            break

        included_map = index_included(payload.get("included"))
        normalized = [normalize_animal(animal, included_map, now) for animal in data]
        upsert_to_supabase(
            records=normalized,
            supabase_url=supabase_url,
            service_key=supabase_service_key,
        )
        total_synced += len(normalized)
        print(f"Page {page}: synced {len(normalized)} animals (total: {total_synced})")

        total_pages = meta.get("pages") or meta.get("pageCount")
        if total_pages and page >= int(total_pages):
            break

        time.sleep(0.25)

    return total_synced


if __name__ == "__main__":
    rg_key = os.environ.get("RESCUEGROUPS_API_KEY")
    sb_url = os.environ.get("SUPABASE_URL")
    sb_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

    if not all([rg_key, sb_url, sb_key]):
        raise RuntimeError(
            "Set RESCUEGROUPS_API_KEY, SUPABASE_URL, and SUPABASE_SERVICE_ROLE_KEY."
        )

    raw_states = os.environ.get("TARGET_STATES", "NC").strip()
    states_filter = [s.strip().upper() for s in raw_states.split(",") if s.strip()] or None
    page_limit = int(os.environ.get("RG_LIMIT", "250"))
    max_pages = int(os.environ.get("RG_MAX_PAGES", "40"))

    count = run_sync(
        rg_api_key=rg_key,
        supabase_url=sb_url,
        supabase_service_key=sb_key,
        limit=page_limit,
        max_pages=max_pages,
        states=states_filter,
    )
    print(f"Sync complete. Upserted {count} records into Supabase.")
