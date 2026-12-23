"""Cheap abstaining steering classifier; concrete directions pass without model cost."""

import re

from app.services.engine_policy import CHIPS


def steering_clarification(body):
    if body.chips or body.clarification:
        return None
    instruction = " ".join((body.instruction + " " + body.voice_transcript).lower().split())
    words = re.findall(r"\w+", instruction)
    # A named field, or an explicit regenerate request, is enough direction:
    # rewrite that unlocked field. Abstaining here made the hook regenerate
    # button return clarification and leave the card unchanged.
    if body.fields:
        return None
    if re.search(r"\b(regenerate|regen|rewrite|variation|refresh)\b", instruction):
        return None
    explicit_directions = {
        "shorter",
        "longer",
        "shorten",
        "expand",
        "simpler",
        "specific",
        "question",
        "educational",
        "examples",
        "promotional",
        "conversational",
        "professional",
        "funny",
        "save",
        "share",
        "follow",
        "comment",
        "chota",
        "chhota",
        "mukhtasar",
        "lamba",
        "asan",
        "asaan",
        "seedha",
        "misal",
        "misaal",
    }
    has_direction = bool(set(words) & explicit_directions) or bool(re.search(r"\d", instruction))
    generic = re.fullmatch(
        r"(?:(?:please|bhai|plz|zara)\s+)*(?:improve(?: it)?|make(?: it)? better|better|change(?: it)?|different|try again|new version|isko better karo|behtar (?:karo|banao)|thoda acha|kuch acha|kuch aur)(?:\s*(?:please|bhai))?[.!?]*",
        instruction,
    )
    if not generic and (has_direction or len(words) >= 6):
        return None
    element = (
        body.fields[0]
        if len(body.fields) == 1 and body.fields[0] in CHIPS
        else next((key for key in CHIPS if key in words), None)
    )
    if element:
        codes = CHIPS[element][:4]
        return {
            "clarification_required": True,
            "question": f"Which direction should change the {element}?",
            "options": [chip.replace("_", " ").capitalize() for chip in codes],
            "option_chips": codes,
            "element": element,
            "charged": False,
            "classifier": "rules_abstain_v1",
        }
    return {
        "clarification_required": True,
        "question": "Which part should change?",
        "options": ["Stronger hook", "Shorter script", "Different tone", "Clearer CTA"],
        "charged": False,
        "classifier": "rules_abstain_v1",
    }
