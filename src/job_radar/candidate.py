import hashlib
import json
from pathlib import Path
from typing import Any

import yaml


def load_candidate_profile(path: Path, repository=None) -> dict[str, Any]:
    """Read the private profile file, or the database copy when the file is absent."""
    if repository is not None and not path.exists():
        value = repository.config_value("profile")
        if value is None:
            raise FileNotFoundError(
                "No candidate profile file and no profile in the database; run config-push"
            )
    else:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Candidate profile must be a YAML object")
    return value


def candidate_profile_hash(profile: dict[str, Any]) -> str:
    canonical = json.dumps(
        profile,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()
