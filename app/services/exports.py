"""Pure rendering of saved content versions; exports never regenerate content."""

import json


def export_content(version, section="full"):
    content = version.data
    if section == "brief":
        keys = {
            "title",
            "concept",
            "angle",
            "hook",
            "alternative_hooks",
            "cta",
            "why_this_will_work",
            "why_it_will_work",
            "references",
        }
    elif section == "script":
        keys = {
            "hook",
            "script",
            "talking_points",
            "cta",
            "caption",
            "audio",
            "audio_music_suggestion",
        }
    elif section == "slides":
        keys = {"slides", "frames", "design", "headline", "body", "caption", "cta"}
    else:
        keys = set(content)
    return {
        "idea_id": version.idea_id,
        "version": version.number,
        "section": section,
        "content": {k: v for k, v in content.items() if k in keys},
        "evidence_snapshot": version.evidence_snapshot,
        "saved_at": version.created_at.isoformat(),
    }


def markdown_export(data):
    lines = [
        f"# Content idea — version {data['version']}",
        "",
        f"Idea: {data['idea_id']}",
        f"Section: {data['section']}",
        "",
    ]
    for key, value in data["content"].items():
        lines += ["## " + key.replace("_", " ").title(), ""]
        if isinstance(value, str):
            lines.append(value)
        else:
            lines += ["```json", json.dumps(value, ensure_ascii=False, indent=2), "```"]
        lines.append("")
    return "\n".join(lines)
