"""Google Cloud Vision document OCR and local prescription text extraction."""
import logging
import re

import requests
from django.conf import settings

logger = logging.getLogger(__name__)
ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"


class OCRUnavailable(Exception):
    """Cloud Vision failed to return every requested page."""


def log_scan_failure(log, provider, exc):
    """Only log HTTP status and known Google reason codes, never request or error text."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    reason = None
    if status in (400, 401, 403, 429):
        try:
            details = response.json()["error"]["details"]
            for detail in details:
                if detail.get("reason") in (
                    "ACCESS_DENIED", "ACCESS_TOKEN_TYPE_UNSUPPORTED", "API_KEY_INVALID",
                    "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED",
                    "API_KEY_HTTP_REFERRER_BLOCKED", "SERVICE_DISABLED", "BILLING_DISABLED",
                    "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED",
                ):
                    reason = detail["reason"]
                    break
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            pass
    log.warning("%s failed (%s, status=%s, reason=%s)", provider, type(exc).__name__, status, reason)


def extract_text(pages):
    """Submit the same base64 JPEG pages as Gemini, in document order."""
    if not pages or not settings.GOOGLE_VISION_API_KEY:
        return ""
    body = {"requests": [
        {"image": {"content": page}, "features": [{"type": "DOCUMENT_TEXT_DETECTION"}]}
        for page in pages
    ]}
    try:
        response = requests.post(
            ENDPOINT, json=body, timeout=(5, 30), allow_redirects=False,
            headers={"x-goog-api-key": settings.GOOGLE_VISION_API_KEY},
        )
        response.raise_for_status()
        results = response.json()["responses"]
        if not isinstance(results, list) or len(results) != len(pages):
            raise ValueError("Incomplete page response")
        texts = []
        for result in results:
            if "error" in result:
                raise ValueError("Page OCR error")
            text = (result.get("fullTextAnnotation") or {}).get("text")
            if not text and result.get("textAnnotations"):
                text = result["textAnnotations"][0].get("description")
            if not isinstance(text, str) or not text.strip():
                return ""
            text.encode("utf-8")  # Reject malformed Unicode before rendering the preview.
            texts.append(text.strip())
        return "\n".join(texts)
    except (requests.RequestException, ValueError, TypeError, KeyError, IndexError,
            AttributeError, RecursionError) as exc:
        # Never log the payload, API key, or provider error message.
        log_scan_failure(logger, "Cloud Vision OCR", exc)
        raise OCRUnavailable from exc


# Recognize medication headings, followed by same-line or wrapped directions.
_STRENGTH = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mcg|µg|mg|g|ml|iu|units?|tablets?|capsules?)\b", re.I)
_HEADER = re.compile(
    r"^(?:rx\s*:?\s*)?(?:\d+[.)]\s*|[-•]\s*)?"
    r"(?:(?:tab(?:let)?|cap(?:sule)?|syrup)\.?\s+)?"
    r"(?P<name>[a-z][a-z0-9+.'-]*(?:\s+[a-z][a-z0-9+.'-]*){0,5})[\s:,-]+$",
    re.I,
)
_FREQUENCY = re.compile(
    r"\b(?:O\.?D|B\.?I?\.?D|T\.?I\.?D|TDS|QID|QD|[01][-\/][01][-\/][01]|"
    r"(?:once|twice|three times|four times) (?:daily|a day)|"
    r"morning(?:\s*(?:and|/)\s*night)?|night|daily)\b", re.I,
)
_DURATION = re.compile(r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|fourteen)\s+(days?|weeks?)\b", re.I)
_CLOCK = re.compile(r"\b(?:\d{1,2}:\d{2}(?:\s*[ap]m)?|\d{1,2}\s*[ap]m)\b", re.I)
_START = re.compile(r"\bstart(?: date| on)?\s*[:=-]?\s*(\d{4}-\d{2}-\d{2})\b", re.I)
_NUMBERS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
_NUMBERS["fourteen"] = 14


def parse_text(text):
    """Extract conservative candidates locally, even during a Gemini outage."""
    if not text or len(text) > 40000:
        return []
    # A wrapped dose or labelled field belongs to the preceding medicine.
    text = re.sub(r"(?im)^\s*(?:medicine|medication)(?: name)?\s*:\s*", "", text)
    text = re.sub(r"(?im)\n[ \t]*(?:dose|dosage|strength)\s*:\s*", " ", text)
    text = re.sub(r"(?im)\n[ \t]*(?=\d+(?:\.\d+)?\s*(?:mcg|mg|g|ml)\b)", " ", text)
    starts = set(_START.findall(text))
    if len(starts) > 1:
        return []
    entries = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if not line or _START.fullmatch(line):
            continue
        if re.match(r"^(?:dispense|refills?|signature|date|doctor|patient|address|age|phone|dr\.)\b", line, re.I):
            continue
        strength = _STRENGTH.search(line)
        continuation = re.match(r"^(?:sig\b|take\b|do not\b|max(?:imum)?\b)", line, re.I)
        if entries and strength and not strength.start() and re.search(
            r"(?:do not exceed|maximum|take)\s*$", entries[-1]["instructions"], re.I
        ):
            continuation = True
        if strength and not continuation:
            header = _HEADER.fullmatch(line[:strength.start()])
            if not header:
                return []
            entries.append({
                "name": header["name"], "dosage": strength.group(),
                "instructions": line[strength.end():].strip(" -,:"),
            })
        elif entries:
            entries[-1]["instructions"] += " " + line

    for entry in entries:
        directions = entry["instructions"].strip()
        # Normalize e.g. "three (3) times daily for seven (7) days".
        normalized = re.sub(r"\bx(?=\d+\s*(?:days?|weeks?)\b)", "x ", directions.lower())
        for word, number in re.findall(r"\b([a-z]+)\s*\((\d+)\)", normalized):
            if word in _NUMBERS:
                if str(_NUMBERS[word]) != number:
                    return []
                normalized = re.sub(rf"\b{word}\s*\({number}\)", word, normalized)
        normalized = re.sub(r"\b(?:3|three) times (?:a day|daily)\b", "three times daily", normalized)
        normalized = re.sub(r"\b(?:2|two) times (?:a day|daily)\b", "twice daily", normalized)
        if re.search(r"\b(?:prn|as needed|if needed|as required|only if|sos)\b", normalized):
            entry["frequency"] = "PRN"
            continue
        if re.search(r"\b(?:weekly|alternate|taper|every other|every \w+ hours?|q\d+h)\b", normalized):
            return []
        frequencies = _FREQUENCY.findall(normalized)
        if len(set(frequencies)) > 1 or len(_DURATION.findall(normalized)) > 1:
            return []
        frequency = frequencies[0] if frequencies else None
        times = _CLOCK.findall(directions)
        if not frequency and not times:
            return []
        duration = _DURATION.search(normalized)
        if duration:
            number, unit = duration.groups()
            days = int(number) if number.isdigit() else _NUMBERS[number]
            entry["duration_days"] = days * (7 if unit.startswith("week") else 1)
        entry.update(
            frequency=frequency,
            frequency_per_day=None if frequency else len(times),
            timings=times, start_date=next(iter(starts), None), instructions=directions,
        )
    return entries
