"""Tests for src/service.py — deliberately crowded with the same names."""


def load_config(path=None):
    """Test double of the real loader: a missing file yields an empty dict."""
    return {}


def route_request(path, handlers):
    """Test double of the router in src/api/service.py: prefix dispatch."""
    for prefix, handler in handlers.items():
        if path.startswith(prefix):
            return handler(path)
    return None


def test_load_config_double():
    """The double mirrors the real contract: {} for a missing file."""
    assert load_config("missing.yaml") == {}


def test_route_request_double():
    """The double mirrors the real router: no prefix match, no handler."""
    assert route_request("/widgets", {}) is None