"""Retake use tags: H3 request fields and advisory method requirements.

Recipes declare their exact placement/guide variant (and the edit mask target)
rather than letting a tag silently choose a model operation.
"""

# Canonical request-field meanings, including the supported alternatives.
TAG_REQUEST_FIELDS = {
    "start": {"role": "timeline", "at": {"frame": 0}, "asset": "media"},
    "end": {"role": "timeline", "at": {"frame": -1}, "modality": "image", "asset": "media"},
    "keyframe": {"roles": ("timeline", "guide"), "at": "at", "asset": "media"},
    "character": {"role": "reference", "asset": "media", "for": "for"},
    "look": {"role": "reference", "asset": "media", "for": "for"},
    "motion": {"roles": ("control", "guide"), "modality": "video", "asset": "media"},
    "source": {"role": "timeline", "asset": "media", "range": "range"},
    "mask": {"field": "media[].edit[].mask.asset", "asset": "media"},
    "voice": {"role": "reference", "modality": "audio", "asset": "media", "range": "range"},
    "layout": {"role": "guide", "asset": "media", "at": "at"},
}

# docs/retake/shots/shot-types.md, section 3. LC's voice is optional.
REQUIRED_TAGS = {
    "K": (),
    "V": ("voice",),
    "LC": ("source",),
    "LM": ("source", "mask", "voice"),
    "R": ("source", "mask", "look"),
    "M": ("start",),
    "E": ("source",),
}


def method_warnings(plan):
    """Missing method inputs are advice, never a validation error."""
    tags = {entry.get("use") for entry in plan.get("inputs", [])}
    return [f"method {method}: missing {tag} input"
            for method in plan.get("method", ())
            for tag in REQUIRED_TAGS.get(method, ()) if tag not in tags]
