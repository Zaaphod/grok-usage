# Contributing

Pull requests are welcome. This project is meant to be useful on machines that are not the author's, so please keep it that way.

## Secrets stay out

- Never commit `config.json`, `*.env` (except `collector.env.example`), cookies, keys, `management.key`, `live_cookie.bin`, `settings.json`, sqlite databases, snapshots, logs, or `output/`.
- Do not add personal hostnames, LAN or tailnet IPs, account emails, team ids, or absolute home/share paths to source or docs. Use placeholders and config/env.
- Review `git diff` before you commit. A cookie or key in a test fixture is not acceptable.
- Docs may show usage *numbers* from a screenshot; they must not show machine names, paths, or IPs.

## Code notes

- `grok_usage_collector.py` must stay portable: Python 3.9+, stdlib + `requests`, no Windows-only or NAS-vendor APIs inside the script. Scheduling and notifications belong in config or the host's cron/timer.
- `grok_usage.py` may use Windows APIs when `os.name == "nt"`, but it should still start on macOS and Linux (cookie file mode 600, no start-menu / toast / DPAPI).
- Keep behavior of existing features unless a change is the point of the PR. Paths and secrets must remain configurable.
- Do not log cookie, Authorization, or key values. The existing redaction helpers should stay in place.

## Tests

Please run at least:

```bash
python3 -m py_compile grok_usage.py grok_usage_collector.py
```

If you have a throwaway `collector.env` (not the real one):

```bash
python3 grok_usage_collector.py --once --config /path/to/collector.env
```

The viewer includes a hidden window-geometry self-test:

```bash
python3 grok_usage.py --test-window-settings --settings-file /tmp/grok-usage-test-settings.json
```

Do not point `--settings-file` or `--config` at a real user settings or secrets path. `--no-gui` should not write the real settings file.

If you add a notify hook in tests, use a no-op command and a temp config.

## Pull requests

Describe what you changed, how you tested it, and confirm the diff is free of secrets and machine-specific paths. Small, focused PRs are easier to review.
