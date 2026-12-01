# Contributing

Thanks for taking a look at transNote. Please keep changes focused and small.

## Before you start

- Read the “隐私、版权与合规” section in `README.md`. Do not add downloaded
  videos, subtitles, screenshots, generated course notes, cookies, API keys,
  or other users’ data to the repository.
- The project is licensed under MIT; by contributing you agree that your
  contribution is submitted under the same license.
- Security issues should be reported privately as described in `SECURITY.md`,
  not in a public issue.

## Development

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
source .venv/bin/activate         # macOS/Linux
pip install -e ".[dev,asr-whisper,web,docx]"
pytest -q
node --check src/transnote/web/static/js/pages/reader.js
```

The full suite is offline; network/model calls are faked in tests. If you
change the web UI, also exercise the reader page with a note containing code
fences, tables, images and math.

## Pull requests

Please include:

- what problem the change solves;
- the commands/tests you ran;
- the affected stage(s), and whether cached artifacts must be invalidated
  (`prompt_version`, `agent_version`, stage fingerprint, etc.);
- screenshots only if they contain no personal data, course content, cookies
  or API keys.

Do not include generated artifacts (`data/`, `notes/`, `exports/`), local
configuration (`config.yaml`), or `secrets/` in a pull request.
