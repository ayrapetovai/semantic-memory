"""API-side routing. A different module from src/service.py."""


def route_request(path, handlers):
    """Dispatch a request to the handler whose prefix matches the path."""
    for prefix, handler in handlers.items():
        if path.startswith(prefix):
            return handler(path)
    return None