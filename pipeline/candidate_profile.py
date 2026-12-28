"""Candidate profile loader.

Loads the contact fields of `career-ops/config/profile.yml` into a small typed
struct for resume tailoring and cover letters (the only remaining consumers).
profile.yml itself stays rich — onboarding writes the full work-auth/
compensation model there for career-ops and the user's browser agent to read
directly (no self-identification answers: #227); this loader deliberately
mirrors only what pipeline code consumes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pipeline.handoff import _dsect, _load_yaml_or_empty


@dataclass
class ApplyProfile:
    full_name: str = ""
    email: str = ""
    city: str = ""
    country: str = ""

    @classmethod
    def load(cls, career_ops: Path) -> "ApplyProfile":
        """Read profile.yml under the given career-ops directory.

        Missing or malformed files and non-mapping sections degrade to empty
        defaults, so callers can fall back to generic phrasing."""
        path = Path(career_ops) / "config" / "profile.yml"
        data = _load_yaml_or_empty(path)

        cand = _dsect(data, "candidate")
        loc = _dsect(data, "location")

        return cls(
            # `or ""`, not get(key, ""): a key with no value after it reads as
            # None, and str(None) put the word "None" in letters (#289).
            full_name=str(cand.get("full_name") or "").strip(),
            email=str(cand.get("email") or "").strip(),
            city=str(cand.get("city") or loc.get("city") or "").strip(),
            country=str(loc.get("country") or "").strip(),
        )
