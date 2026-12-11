---
type: Design
title: "Accepted formats"
description: "Accepted formats and upload caps, the upload API, pending originals, Drive classes and the frontend"
status: stable
tags: [file-parsers]
---
# formats.md: accepted formats, upload API, pending originals, Drive classes and the frontend

## Accepted formats

`file_parsers/formats.py` holds this table for the API, the Drive import and the parser; the frontend reads the
same rows from `backend/src/api/fixtures/upload-formats.json`, which a backend test keeps equal to it.

| Format | Extension | Canonical media type | Upload cap |
|---|---|---|---|
| PDF | `.pdf` | `application/pdf` | 100 MiB |
| Word | `.docx` | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | 50 MiB |
| PowerPoint | `.pptx` | `application/vnd.openxmlformats-officedocument.presentationml.presentation` | 50 MiB |
| Excel | `.xlsx` | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | 50 MiB |
| HTML | `.html` | `text/html` | 10 MiB |
| Markdown | `.md` | `text/markdown` | 10 MiB |
| CSV | `.csv` | `text/csv` | 10 MiB |
| draw.io diagram | `.drawio` | `application/vnd.jgraph.mxfile` | 10 MiB |
| draw.io diagram (SVG) | `.drawio.svg` | `application/vnd.graphico.drawio-svg` | 10 MiB |
| draw.io diagram (PNG) | `.drawio.png` | `application/vnd.graphico.drawio-png` | 10 MiB |

The two `drawio-*` types are invented, so that every step can route on the stored type. The diagram formats are not
converted by Docling: `file_parsers/diagrams` (standard library only) turns every page into Markdown (parser
`drawio-convert`, one document per file; its Markdown is capped at 10 MiB, a label at 300 characters and a group title at three levels, and an upload has no diagram name, so it starts `# Diagram`; the mapping is in [../sources/importers.md](../sources/importers.md#diagramsnet-link)).

The same files can be added from a diagrams.net link ([../sources/importers.md](../sources/importers.md#diagramsnet-link)).
Legacy `.doc`, `.ppt` and `.xls`, and every other type, are refused ([roadmap.md](roadmap.md#deferred-features)).

## Upload API

- The file extension picks the format and its canonical type; the longest suffix wins, so `.drawio.svg` and `.drawio.png`
  are diagrams and a plain `.svg` or `.png` is refused. The `Content-Type` header must agree, except
  for browser quirks: an empty type or `text/plain` for `.md`, `text/plain` or `application/vnd.ms-excel` for
  `.csv`; for `.drawio` an empty type, `text/xml`, `application/xml` or `application/octet-stream`; for `.drawio.svg` the same and `image/svg+xml`; for `.drawio.png` an empty type, `application/octet-stream` or `image/png`. The stored `documents.media_type` is always the canonical type. With no extension, or one that is
  not in the table (`.txt`, `.htm`), only a header that names an accepted type decides (`notes.txt` sent as
  `text/markdown` is Markdown), and the quirk headers are refused. A legacy extension is always refused.
- The stream checks only what the first bytes show: `%PDF-` for PDF, a ZIP header (`PK\x03\x04`) for Word,
  PowerPoint and Excel, UTF-8 without NUL bytes for text (`.drawio` and `.drawio.svg` included), the PNG signature for `.drawio.png`. It counts bytes against the cap while it streams
  the body, with no temporary file and no full buffering. Deeper checks belong to the parse
  ([limits.md](limits.md)).
- A refusal uses `unsupported_format` (415) or `file_too_large` (413) ([errors.md](errors.md#error-codes)).
- Single uploads and batch uploads follow the same rules.

## One format per conversion

A file is converted only as its stored format. Docling picks its converter from the file's bytes, so a
conversion allows only the stored format, and the guard refuses a mismatch before Docling runs: a text format
whose first bytes are a PDF or a ZIP (after an optional UTF-8 byte order mark), or an OOXML file whose
`[Content_Types].xml` declares another format's main document. A mismatch ends as `document_parse_failed`.
Without this rule a PDF stored as Markdown, or a workbook stored as a Word file, would skip the limits of its
real format.

## Pending originals

- An uploaded file waits in PostgreSQL (`pending_originals` for the header, `pending_original_chunks` for the bytes)
  under the id of its document until its parse ends; then its rows are deleted. A document has at most one waiting
  file. The file is written before its document row (under the id the new document gets); an upload that reads a
  failed document again moves its file to that document's id in the same transaction. The media type of the file is
  `documents.media_type`; the file name of an upload never reaches the store.
- Removal of a source deletes the waiting files of its deleted documents after the removal commits, one short
  transaction each. The sweep of the parser (once a minute, [runtime.md](runtime.md#the-parser-loop)) deletes
  bytes that no waiting document needs any more.

## Drive import

- Drive classifies a file by its MIME type (DATA-GDUI-0001.AC5), with one exception below, inside the existing categories, with
  no migration (decision N1 of [decisions/docling-replaces-pymupdf.md](decisions/docling-replaces-pymupdf.md#decided-questions)):

| Drive MIME type | Category | Processing class |
|---|---|---|
| PDF | PDF | processed |
| Word, PowerPoint, Excel (OOXML) | Word, PowerPoint, Excel | processed |
| Legacy Word, PowerPoint, Excel | Word, PowerPoint, Excel | stored only |
| `text/html`, `text/markdown`, `text/csv` | other files | processed |
| `text/plain` (even a `.md` file), images, video, everything else | as before | stored only |
| `application/vnd.jgraph.mxfile` (and the legacy `.realtime`, `.rtlegacy`) | other files | processed |
| Google Docs, Slides, Sheets | Google | converted by `drive-convert`, not by the file parsers |

- **The name wins for draw.io.** A file named `.drawio`, `.drawio.svg` or `.drawio.png` (case-insensitive, with a base name) is
  other files, processed, whatever its MIME type (Drive reports `image/png`, `text/xml` or `application/octet-stream`); its format
  is the one its name says. A plain `.png` or `.svg` stays an image.
- A processed file is imported as a document with its canonical type and key, and deduplicated by content
  hash like a PDF.
- The Drive import does not apply the upload caps while it downloads; the guard holds the Office and text
  caps again before conversion, and a Drive PDF is limited by its page count ([limits.md](limits.md#parse-limits),
  [roadmap.md](roadmap.md#known-gaps)).
- Files imported as stored only before the parser read their type keep their key and get no document row; a
  re-import of the source turns them into documents.

## Frontend

- The Local files picker accepts the formats by extension, case-insensitive, and sends the canonical
  `Content-Type`, never the browser's `file.type`. Other files are not sent; one toast names them and lists
  the accepted types and their caps.
- A 413 shows which files are over which cap (`details.max_bytes`).
- The texts of the Local files menu and the Drive import summary name the read formats.
