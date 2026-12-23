"""Validate quoted draft-review evidence against the exact saved assignment."""

from app.core.errors import AppError


def validate_alignment(assessment, assignment, transcript):
    spoken_roots = {
        "hook",
        "alternative_hooks",
        "angle",
        "title",
        "script",
        "talking_points",
        "cta",
        "concept",
        "premise",
        "payoff",
    }
    for finding in assessment.alignment:
        if finding.assigned_path[0] not in spoken_roots:
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "Transcript review cannot verify visual instructions", 502
            )
        roots = {
            "hook": {"hook", "alternative_hooks", "script"},
            "premise": {"angle", "concept", "premise", "title"},
            "talking_points": {"script", "talking_points"},
            "payoff": {"payoff", "script"},
            "cta": {"cta", "script"},
        }
        root = finding.assigned_path[0]
        if root not in roots.get(finding.element, set()):
            raise AppError(
                "DRAFT_EVIDENCE_INVALID",
                f"Review element does not match its assigned path: {finding.element} cannot use {root}",
                502,
            )
        if root == "script":
            path = finding.assigned_path
            beats = assignment.get("script", [])
            index = path[1] if len(path) >= 3 else None
            if not isinstance(index, int) or not 0 <= index < len(beats):
                raise AppError(
                    "DRAFT_EVIDENCE_INVALID", "Review must identify the exact script beat", 502
                )
            role = beats[index].get("role") if isinstance(beats[index], dict) else None
            required_role = {
                "hook": "hook",
                "payoff": "payoff",
                "cta": "cta",
                "talking_points": "body",
            }.get(finding.element)
            if required_role and role != required_role:
                raise AppError(
                    "DRAFT_EVIDENCE_INVALID",
                    "Review element does not match the script beat role",
                    502,
                )
        value = assignment
        try:
            for part in finding.assigned_path:
                if isinstance(value, dict) and isinstance(part, str):
                    value = value[part]
                elif isinstance(value, list) and isinstance(part, int) and 0 <= part < len(value):
                    value = value[part]
                else:
                    raise ValueError()
        except (KeyError, ValueError, IndexError, TypeError):
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "Review referenced a nonexistent assigned element", 502
            ) from None
        if not isinstance(value, str) or finding.assigned_quote not in value:
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "Assigned quote did not match the saved version", 502
            )
        if finding.draft_quote is not None and (
            not finding.draft_quote.strip() or finding.draft_quote not in transcript
        ):
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "Draft quote did not match the supplied transcript", 502
            )
        if finding.verdict in {"kept", "changed"} and finding.draft_quote is None:
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "Alignment claim needs a delivered transcript quote", 502
            )
        if finding.verdict == "omitted" and finding.draft_quote is not None:
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "An omitted element cannot have a delivered quote", 502
            )
        if finding.verdict == "omitted" and finding.assigned_quote in transcript:
            raise AppError(
                "DRAFT_EVIDENCE_INVALID", "An exact delivered quote cannot be labelled omitted", 502
            )
    required = set()
    for element, keys in {
        "hook": {"hook"},
        "premise": {"angle", "concept", "premise"},
        "talking_points": {"script", "talking_points"},
        "cta": {"cta"},
        "payoff": {"payoff"},
    }.items():
        if any(assignment.get(key) for key in keys):
            required.add(element)
    if any(
        isinstance(beat, dict) and beat.get("role") == "payoff"
        for beat in assignment.get("script", [])
    ):
        required.add("payoff")
    if required - {finding.element for finding in assessment.alignment}:
        raise AppError(
            "DRAFT_REVIEW_INCOMPLETE",
            "Review every assigned spoken element: hook, premise, talking points, payoff and CTA when present",
            502,
        )
