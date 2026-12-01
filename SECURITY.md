# Security Policy

## Reporting a vulnerability

Please **do not open a public issue** for a security problem, and never paste
real API keys, Bilibili cookies, `SESSDATA`, private paths, or downloaded
course content into an issue or screenshot.

Use GitHub's **“Report a vulnerability”** / private security advisory flow for
this repository instead. Include:

- affected version or commit;
- a minimal reproduction;
- impact and any suggested fix;
- whether the issue requires the server to be exposed beyond `127.0.0.1`.

If you accidentally exposed a credential, revoke/rotate it immediately:
Bilibili cookies can be invalidated by logging out or changing the password;
LLM API keys should be revoked in the provider console.

## Threat model

transNote is a local, single-user tool:

- The web server binds to `127.0.0.1` by default and has **no authentication**.
  Do not expose it to a LAN or the public internet (`app.allow_lan` is an
  explicit opt-in and should only be used on a trusted network).
- Cookies and API keys are stored under `secrets/` and `config.yaml`; both are
  gitignored. Never commit them.
- The app reads local media/subtitles and calls user-configured LLM/Bilibili
  endpoints. Only configure endpoints you trust.
- Generated notes, screenshots, and downloaded media may contain third-party
  copyrighted material. This is a content-licensing issue, not a server
  vulnerability; see the “隐私、版权与合规” section in the README.

## Supported versions

Security fixes are applied to the current `main` branch. Older snapshots are
not maintained.
