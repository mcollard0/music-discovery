"""Load private configuration and normalize deprecated time-setting names."""
import json
import logging
from pathlib import Path


LOG = logging.getLogger("music-discovery-config")
LEGACY_SETTING_RENAMES = {
    "request_delay": "request_delay_sec",
    "download_delay_min": "download_delay_min_sec",
    "download_delay_max": "download_delay_max_sec",
    "minimum_duration": "minimum_duration_sec",
    "maximum_duration": "maximum_duration_sec",
}


def normalize_config(config):
    if not isinstance(config, dict):
        raise ValueError("configuration must be a JSON object")
    normalized = dict(config)
    for legacy, canonical in LEGACY_SETTING_RENAMES.items():
        if legacy in normalized and canonical in normalized:
            raise ValueError(f"configuration cannot define both {legacy} and {canonical}")
        if legacy in normalized:
            normalized[canonical] = normalized.pop(legacy)
            LOG.warning("Configuration key %s is deprecated; use %s", legacy, canonical)
    return normalized


def load_config(path):
    return normalize_config(json.loads(Path(path).read_text()))
