"""Core service helpers for the widget app."""

import os


def load_config(path=None):
    """Load settings from a YAML file and return them as a plain dict.

    The path defaults to config/app.yaml relative to the project root.
    """
    path = path or os.path.join("config", "app.yaml")
    try:
        import yaml
    except ImportError:
        return {}
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def serve(app, port=8080):
    """Run the widget app on the given port (blocking)."""
    print("widget-service listening on", port)
    app.run(port=port)