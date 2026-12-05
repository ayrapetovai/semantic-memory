"""Settings loader for the fixture app."""

import json


def parse_config(path):
    """Parse a JSON config file. Original doc marker: OLD_DOC_MARKER."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_settings(name):
    """Load settings by name."""
    return {"name": name, "retries": 3}


def run():
    """Entrypoint: read the config and load the settings."""
    return load_settings(parse_config("config/app.json"))