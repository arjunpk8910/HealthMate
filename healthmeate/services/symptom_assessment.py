"""Informational symptom matching. Doctor selection always uses the live directory."""
import re
from dataclasses import dataclass
from urllib.parse import urlencode

from django.urls import reverse

from ..models import Doctor


@dataclass(frozen=True)
class Symptom:
    aliases: str
    specialty: str
    causes: tuple[str, ...]


# This order is the picker order. Clinical priority is handled separately below.
SYMPTOMS = {
    "Headache": Symptom(r"headaches?|head pain|migraines?", "Neurologist",
                        ("Migraine, especially with nausea or light sensitivity", "Dehydration")),
    "Body pain": Symptom(r"body (?:pain|aches?)|muscle (?:pain|aches?)|aching body", "General Physician",
                         ("Muscle strain after activity", "A viral infection such as flu")),
    "Fever": Symptom(r"fever(?:ish)?|high temperature", "General Physician",
                     ("A viral infection such as flu", "A bacterial infection")),
    "Cough": Symptom(r"cough(?:ing)?|coughs", "Pulmonologist",
                     ("A respiratory infection", "An allergy")),
    "Sore throat": Symptom(r"sore throat|throat pain|throat hurts", "ENT Specialist",
                           ("A viral throat infection", "Strep throat")),
    "Tiredness": Symptom(r"fatigue[d]?|tired(?:ness)?|exhausted|exhaustion", "General Physician",
                         ("Disrupted sleep", "Iron deficiency anaemia")),
    "Vomiting": Symptom(r"vomit(?:ing|ed)?|throwing up|being sick", "Gastroenterologist",
                         ("A stomach infection", "Food poisoning")),
    "Shortness of breath": Symptom(r"short(?:ness)? of breath|breathless(?:ness)?|difficulty breathing",
                                   "Pulmonologist", ("Asthma", "A chest infection", "A heart problem")),
    "Chest pain": Symptom(r"chest (?:pain|pressure|tightness)|pain in (?:my |the )?chest", "Cardiologist",
                          ("A heart problem such as angina or a heart attack", "A chest infection")),
    "Dizziness": Symptom(r"dizziness|dizzy|lightheaded(?:ness)?|vertigo", "Neurologist",
                         ("An inner ear problem", "Dehydration")),
    "Joint or back pain": Symptom(r"joint or back pain|(?:joint|back|knee|shoulder) (?:pain|aches?)|backache",
                                  "Orthopedic", ("A sprain or muscle strain", "Arthritis affecting a joint")),
    "Skin rash or itching": Symptom(r"(?:skin )?rash(?:es)?|itch(?:y|ing)|hives", "Dermatologist",
                                    ("Eczema", "An allergic skin reaction")),
    "Stomach pain": Symptom(r"(?:stomach|abdominal|belly|tummy) (?:pain|ache|cramps?)|stomachache",
                            "Gastroenterologist", ("Indigestion", "A stomach infection")),
    "Peeing more often": Symptom(r"(?:peeing|urinating) more(?: often| than usual)?|frequent urination|urinary frequency",
                                 "Urologist", ("A urinary tract infection", "Diabetes")),
    "Swollen arms or legs": Symptom(r"swollen (?:arms?|legs?|ankles?|feet)|(?:arm|leg|ankle) swelling|oedema|edema",
                                    "Internal Medicine", ("Fluid retention related to heart or kidney problems",
                                                          "A medication side effect")),
    "Unexplained weight loss": Symptom(r"(?:unexplained |unintentional )?weight loss|losing weight without trying",
                                       "Internal Medicine", ("An overactive thyroid", "Diabetes")),
    "Numbness or tingling": Symptom(r"numb(?:ness)?|tingling|pins and needles", "Neurologist",
                                    ("Pressure on a nerve", "Nerve damage associated with diabetes")),
}
# Previously rendered pickers can still submit the old names. Nausea is distinct from vomiting.
LEGACY = {"Nausea": Symptom(r"nausea|nauseous|feeling sick", "Gastroenterologist",
                            ("A stomach infection", "Acid reflux, particularly with heartburn after meals"))}
RULES = {**SYMPTOMS, **LEGACY}


def normalize_symptom(name):
    return "Tiredness" if name == "Fatigue" else name


START_ACTIONS = {"symptom assessment", "check symptoms & wellness", "check symptoms and wellness", "symptoms"}
EMERGENCY = re.compile(
    r"\b(chest (?:pressure|tightness)|trouble breathing|struggling to breathe|gasping|"
    r"(?:can’t|can't|cannot) breathe|confusion|confused|fainting|passed out|seizures?|"
    r"(?:sudden|one.sided|new) (?:weakness|numbness)|slurred speech|trouble speaking|face drooping|"
    r"stiff neck|worst headache|thunderclap|sudden(?:ly)? (?:severe |intense )?headache|"
    r"headache.{0,30}sudden(?:ly)?|vomiting blood|severe (?:abdominal|stomach) pain|"
    r"swollen (?:lips|tongue|throat)|(?:tongue|throat) swelling|cannot swallow)\b", re.I,
)


def _recommend(specialty):
    available = Doctor.objects.filter(status=Doctor.STATUS_AVAILABLE).order_by("-rating", "pk")
    doctor = available.filter(specialty__iexact=specialty).first()
    if not doctor and specialty != "General Physician":
        doctor = available.filter(specialty__iexact="General Physician").first()
    if not doctor:
        return None
    query = urlencode({"doctor_id": doctor.slug})
    return {
        "id": doctor.pk, "slug": doctor.slug, "name": doctor.name, "specialty": doctor.specialty,
        "hospital": doctor.hospital, "experience": doctor.experience, "fee_inr": doctor.fee_inr,
        "booking_url": f"{reverse('dr_booking')}?{query}",
        "fallback": doctor.specialty.casefold() != specialty.casefold(),
    }


def _present(pattern, text):
    return any(
        not re.search(r"\b(no|without|not|denies)\s+$", text[:match.start()])
        for match in re.finditer(pattern, text)
    )


def _emergency(selected, text):
    if _present(EMERGENCY, text):
        return True
    if "Chest pain" in selected and (
        selected & {"Shortness of breath", "Dizziness", "Vomiting", "Nausea", "Swollen arms or legs"}
        or re.search(r"\b(sudden|severe|persistent|ongoing|sweat\w*|crushing|spreading|right now)\b", text)
    ):
        return True
    if "Shortness of breath" in selected and (
        selected & {"Skin rash or itching", "Swollen arms or legs"}
        or re.search(r"\b(sudden|severe|at rest|blue lips)\b", text)
    ):
        return True
    if "Numbness or tingling" in selected and re.search(r"\b(sudden\w*|one side|one-sided|weakness)\b", text):
        return True
    if "Stomach pain" in selected and re.search(r"\b(sudden|severe)\b", text):
        return True
    return bool("Peeing more often" in selected and selected & {"Vomiting", "Stomach pain"}
                and (selected & {"Tiredness", "Unexplained weight loss"} or "thirst" in text))


def _triage(selected):
    # Prefer a specific symptom over a nonspecific one, regardless of checkbox order.
    priority = (
        "Chest pain", "Shortness of breath", "Numbness or tingling", "Swollen arms or legs",
        "Peeing more often", "Unexplained weight loss", "Fever", "Joint or back pain",
        "Skin rash or itching", "Headache", "Stomach pain", "Vomiting", "Dizziness",
        "Sore throat", "Cough", "Nausea", "Body pain", "Tiredness",
    )
    rules = [RULES[name] for name in priority if name in selected]
    specialty = rules[0].specialty
    causes = []
    advice = "Seek emergency care for chest pain, severe breathing difficulty, confusion or fainting."
    if "Chest pain" in selected:
        advice = ("If you have chest pain now, call local emergency services immediately. "
                  "Do not wait for a booking. Even if it has stopped, get prompt medical advice.")
    elif "Shortness of breath" in selected:
        advice = ("Get urgent medical advice now for unexplained breathlessness. If breathing is severe, "
                  "you cannot speak normally or your lips turn blue, call emergency services immediately.")
    elif "Peeing more often" in selected and selected & {"Tiredness", "Unexplained weight loss"}:
        specialty = "Endocrinologist"
        causes.append("Diabetes")
        advice = "Seek urgent assessment today for possible high blood sugar. " + advice
    elif "Fever" in selected and selected & {"Cough", "Sore throat", "Body pain"}:
        causes.append("A viral infection such as flu")
    elif "Headache" in selected:
        advice += " A sudden severe headache, new weakness or trouble speaking also needs emergency care."
    elif "Swollen arms or legs" in selected:
        advice = "Seek urgent care for unexplained, sudden or one-sided swelling. " + advice
    elif "Unexplained weight loss" in selected:
        advice = "Arrange a medical review promptly for unexplained weight loss. " + advice
    # Include causes from more than one selected symptom before adding alternatives.
    for group in zip(*(rule.causes for rule in rules)):
        causes.extend(group)
    return specialty, list(dict.fromkeys(causes))[:3], advice


def assessment_turn(prompt, state):
    text = " ".join(prompt.casefold().split())
    if text in START_ACTIONS:
        return "Choose one or more symptoms. You can add details like when they started in the message box.", {
            "topic": "assessment", "choices": list(SYMPTOMS),
        }
    selected = [name for name, rule in RULES.items()
                if _present(rf"\b(?:{rule.aliases})\b", text)]
    if state.get("topic") == "assessment_result" and (
        selected or re.search(r"\b(days?|weeks?|hours?|since|mild|moderate|recurring|persistent|severe|sudden)\b", text)
    ):
        previous = [normalize_symptom(name) for name in state.get("selected", [])]
        selected = list(dict.fromkeys([*(name for name in previous if name in RULES), *selected]))
    symptoms = set(selected)
    if _emergency(symptoms, text):
        return "Your description may include an emergency warning sign.", {
            "topic": "urgent", "assessment": {
                "urgent": True, "symptoms": selected, "conditions": [], "doctor": None,
                "recommended_specialty": "Cardiologist" if "Chest pain" in symptoms else None,
                "red_flags": "If this is happening now, call local emergency services immediately. Do not wait for a routine appointment.",
            },
        }
    if not selected:
        return None
    if state.get("topic") not in {"assessment", "assessment_result"} and not (
        any(re.fullmatch(RULES[name].aliases, text.rstrip(".!?")) for name in selected)
        or re.search(r"\b(i have|i feel|i am|i’m|i'm|i've got|i am having|my symptoms)\b", text)
        or symptoms & {"Chest pain", "Shortness of breath"}
    ):
        return None

    specialty, conditions, warning = _triage(symptoms)
    return "These are possible explanations, not a diagnosis. See a clinician if symptoms persist or worsen.", {
        "topic": "assessment_result", "selected": selected, "assessment": {
            "symptoms": selected, "conditions": conditions, "recommended_specialty": specialty,
            "doctor": _recommend(specialty), "red_flags": warning, "urgent": False,
            "follow_up_only": bool(symptoms & {"Chest pain", "Shortness of breath"}),
        },
    }
