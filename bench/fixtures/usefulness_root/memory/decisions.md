# decisions

## Decision stream

- (2026-01-01, superseded 2026-11-15) We use pipenv for dependency management.
- (2026-11-15) Dependencies are managed with a plain venv plus requirements.txt; pipenv is not used.
- (2026-11-20) The request router lives in api/service.py and dispatches by path prefix.
- (2026-11-20) load_config was refactored to read settings from service.py.
- (2026-11-25) The app reads its log level from config/app.yaml.