# server-api

## Decision stream

- (2026-11-23) The shared `opencode serve` HTTP API authenticates with basic auth username `opencode` and the password from `~/.config/opencode/service.json`; `GET /api/session/active` lists running sessions.
