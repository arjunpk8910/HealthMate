"""Server-side Groq adapter. Never log headers, medical content or response bodies."""
import logging

import requests
from django.conf import settings

from .symptom_assessment import SYMPTOMS

logger = logging.getLogger(__name__)
ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"


def complete(messages):
    if not settings.GROQ_API_KEY:
        return ""
    body = {
        "model": settings.GROQ_CHAT_MODEL,
        "messages": messages,
        "max_completion_tokens": 2048,
    }
    try:
        response = requests.post(
            ENDPOINT, json=body, timeout=(5, 25), allow_redirects=False,
            headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"},
        )
        response.raise_for_status()
        choice = response.json()["choices"][0]
        content = choice["message"]["content"]
        if choice.get("finish_reason") in (None, "stop") and isinstance(content, str):
            return content.strip()
    except (requests.RequestException, ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        logger.warning("Groq request failed (%s)", type(exc).__name__)
    return ""


def chat(prompt, history):
    routing = "; ".join(f"{name} → {rule.specialty}" for name, rule in SYMPTOMS.items())
    messages = [{"role": "system", "content": (
        "You are HealthMate, a supportive health information assistant. Use the conversation "
        "to answer follow-ups directly. Use short paragraphs or bullets and one relevant question "
        "when useful. Do not diagnose, prescribe or recommend dosage changes. Include a short "
        "non-diagnostic disclaimer for medical guidance. For possible emergencies, prioritize "
        "immediate local emergency care. Never invent records, availability or actions. "
        "For Symptom Assessment follow-ups, consider the selected symptoms together. Discuss "
        "only informational possibilities, relevant warning signs and the type of clinician to see. "
        "Ask about duration or severity if missing. Never invent a doctor or booking URL. "
        f"HealthMate's symptom choices and suggested follow-up specialties are {routing}. "
        "Emergency advice always takes priority over a booking. For chest pain or breathlessness "
        "only discuss routine follow-up after urgent care. HealthMate matches doctors in its directory. "
        "You cannot change appointments or reminders. Direct account tasks to HealthMate's tools."
    )}]
    # Keep role boundaries and exclude previous tool results, files and unrequested records.
    turns = [m for m in history or [] if m.get("conversational") and m.get("role") in ("user", "assistant")]
    for turn in turns[-12:]:
        messages.append({"role": turn["role"], "content": turn["text"][:3000]})
    messages.append({"role": "user", "content": prompt})
    return complete(messages)
