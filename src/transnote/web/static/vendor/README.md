# Vendored browser libraries

These files are served locally so the app keeps working offline and under the
strict CSP in `index.html` (`script-src 'self'`). Do not load them from a CDN.

| file | version | license | source |
| --- | --- | --- | --- |
| `marked.min.js` | 15.0.12 | MIT | https://github.com/markedjs/marked |
| `katex.min.js`, `katex.min.css`, `auto-render.min.js`, `fonts/` | 0.16.11 | MIT | https://github.com/KaTeX/KaTeX |
| `purify.es.js` | 3.4.18 | MPL-2.0 OR Apache-2.0 (used here under Apache-2.0) | https://github.com/cure53/DOMPurify |
| `qrcode.js` | 1.4.4 | MIT | https://github.com/kazuhikoarase/qrcode-generator |

See [`THIRD_PARTY_NOTICES.md`](../../../../../THIRD_PARTY_NOTICES.md) for the
full notices and license texts. Do not remove the license headers from the
vendored files when updating them.

## Updating DOMPurify

1. Download the ES module build:
   `https://unpkg.com/dompurify@<version>/dist/purify.es.mjs`
2. Save it as `purify.es.js` (keep the license header).
3. Bump the `?v=` query on the import in `js/pages/reader.js` and on the other
   static assets in `index.html` / JS imports.
4. Run `node --check` on the JS files and exercise the reader page with a note
   containing code fences, tables, images and math.

`purify.es.js` is intentionally the ESM build: it is imported by `reader.js`,
so the browser evaluates it before the reader code and no `window.DOMPurify`
global is needed.

## Updating qrcode-generator

1. Download `https://unpkg.com/qrcode-generator@<version>/qrcode.js`.
2. Save it as `qrcode.js` (keep the MIT header).
3. Bump the `<script src="/static/vendor/qrcode.js?v=...">` query in
   `index.html`; it exposes the global `qrcode` used by the settings page.
