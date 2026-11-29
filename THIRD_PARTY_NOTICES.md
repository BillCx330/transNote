# Third-Party Notices

transNote itself is released under the MIT License; see [LICENSE](LICENSE).

This project vendors a small number of browser libraries so the UI works
offline and under a strict `script-src 'self'` CSP. Their licenses and
copyright notices are reproduced below. Python/runtime dependencies are not
vendored; they are installed separately and remain under their own licenses.

## Bundled browser libraries

### marked

- Version: 15.0.12 (see the header in `src/transnote/web/static/vendor/marked.min.js`)
- License: MIT
- Copyright: 2011-2025, Christopher Jeffrey
- Source: https://github.com/markedjs/marked

### KaTeX

- Version: 0.16.11
- Files: `katex.min.js`, `katex.min.css`, `auto-render.min.js`, and `fonts/`
- License: MIT
- Copyright: 2013-2020, Khan Academy and other contributors
- Source: https://github.com/KaTeX/KaTeX

The bundled KaTeX fonts are distributed as part of KaTeX under the same MIT
license. KaTeX's upstream LICENSE is included in the repository referenced
above.

### DOMPurify

- Version: 3.4.18
- File: `src/transnote/web/static/vendor/purify.es.js`
- License: dual-licensed under MPL-2.0 OR Apache-2.0
- Copyright: Cure53 and other contributors
- Source: https://github.com/cure53/DOMPurify

This project uses DOMPurify under the Apache License 2.0. The full license
text is available in [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt).

### qrcode-generator

- Version: 1.4.4
- File: `src/transnote/web/static/vendor/qrcode.js`
- License: MIT
- Copyright: 2009, Kazuhiko Arase
- Source: https://github.com/kazuhikoarase/qrcode-generator

“QR Code” is a registered trademark of DENSO WAVE INCORPORATED. The library
itself is MIT-licensed; the trademark notice is retained from its header.

## MIT License text

The following text applies to marked, KaTeX, and qrcode-generator:

```text
MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Python dependencies

The main runtime dependencies are installed from PyPI and are not bundled in
this repository. Their licenses are declared by their respective packages;
the principal ones are:

- typer, rich, pydantic, pydantic-settings, Jinja2, fastapi, uvicorn,
  python-docx, faster-whisper: MIT/BSD-compatible permissive licenses.
- httpx: BSD-3-Clause.
- tenacity: Apache-2.0.
- PyYAML: MIT.
- opencc-python-reimplemented: Apache-2.0.
- yt-dlp: Unlicense.
- pytest and the development tools: MIT/BSD-compatible permissive licenses.

Optional CUDA wheels (`nvidia-cublas-cu12`, `nvidia-cudnn-cu12`) are
proprietary NVIDIA distributions; installing them is the user's choice and
they are not redistributed here. FunASR, if installed, remains under its own
upstream license.

## External tools and models

- **ffmpeg**: not bundled. Most builds are LGPL-2.1-or-later; some builds are
  GPL. Check the license of the build you install before redistributing it.
- **Whisper / faster-whisper models**: model weights have their own upstream
  licenses and usage terms; they are downloaded at runtime, not committed.
- **Bilibili content**: videos, subtitles, screenshots, and lecture notes
  belong to their respective authors. This repository does not include
  downloaded media, subtitles, or generated course notes.
