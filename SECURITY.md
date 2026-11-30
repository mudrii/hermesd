# Security Policy

## Supported Versions

Security fixes are supported for the [latest published release](https://github.com/mudrii/hermesd/releases/latest). Please upgrade to that version before reporting an issue.

| Version | Supported |
|---------|-----------|
| Latest release | Yes |
| Older releases | No |

## Reporting a Vulnerability

Please report vulnerabilities privately via [GitHub private vulnerability reporting](https://github.com/mudrii/hermesd/security/advisories/new) rather than opening a public issue. If private reporting is unavailable, open a minimal issue asking for a private contact channel and do not include exploit details.

Please include your hermesd version (`hermesd --version`), the Hermes Agent version, and steps to reproduce.

## Security Model Notes

- **Read-only by design** — hermesd leaves the monitored Hermes home untouched. SQLite queries use read-only connections. Any staging copies and transient SQLite sidecars remain in a private temporary directory outside the Hermes home. The explicit `--snapshot-file PATH` export also requires a destination outside the Hermes home.
- **Secret redaction** — `~/.hermes/` contains real user secrets (API keys, auth tokens, credentials). hermesd redacts secret-bearing config values, MCP server arguments/URLs, and credential pool metadata before rendering, but snapshots may still include sensitive paths and identifiers from your environment — review output before sharing.
- **No external network access** — hermesd makes no outbound internet or remote network requests. All reads are local: files and read-only SQLite snapshots under `~/.hermes/`, bounded read-only local subprocesses (`git` for checkpoint metadata and the installed Hermes Agent checkout's version, and `ps` on non-Linux hosts for PID identity verification), and — only when explicitly armed by the gateway heartbeat — a read-only local loop-tick witness probe over the local Unix socket or `127.0.0.1` loopback port.
