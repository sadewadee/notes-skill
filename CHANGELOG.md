# Changelog

## 1.1.0

First public release.

- The MCP endpoint has no built-in default. It is read from the `NOTES_MCP_URL` environment variable or, when that is unset or empty, from the first line of `~/.config/notes-skill/mcp-url.txt` that is not blank and does not start with `#`. Without an endpoint, `login`, `push`, a real `sync-all`, the worker and the hook report that it is not configured and stop. `scan`, `sync-all --dry-run` and `summarize <file> --print` need no endpoint.
- The marketplace is named `notes-skill`, so the install id is `notes-skill@notes-skill`.
- Added the MIT `LICENSE` file.

Upgrading from a local 1.0.x install: set the endpoint once, with `NOTES_MCP_URL` or `mcp-url.txt`. Until then the hook reports that the endpoint is not configured.
