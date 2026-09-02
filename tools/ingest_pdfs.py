"""Ingest PDFs into a batch from the command line (PROJECT.md §1 stages 1–2).

Same code path the upload endpoint uses — intake validation, hashing, duplicate
detection, storage, and queueing — without needing the API or a browser. This is
the tool for loading a directory of invoices or reproducing an intake decision.

    python tools/ingest_pdfs.py .tmp/samples/*.pdf
    python tools/ingest_pdfs.py invoices.zip --mode agentic_ocr
    python tools/ingest_pdfs.py ./inbox --user admin@example.com

Files are validated individually: a non-PDF, an encrypted PDF or an oversized
file is skipped with a reason and the rest of the batch still runs.
"""

from __future__ import annotations

import argparse
from pathlib import Path

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path.
from _common import die, emit, field, heading, resolve_path, run
from app.core.logging import configure_logging
from app.db.enums import ExtractionMode
from app.db.session import session_scope
from app.parsing.intake import IntakeResult, process_upload
from app.pipeline.ingest import ingest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("paths", nargs="+", help="PDF files, .zip archives, or directories")
    parser.add_argument(
        "--mode",
        choices=[m.value for m in ExtractionMode],
        default=ExtractionMode.LLM_VISION.value,
        help="extraction mode for this batch (default: llm_vision)",
    )
    parser.add_argument(
        "--user", default="cli:ingest_pdfs",
        help="auth_user_id recorded as the batch owner",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    return parser.parse_args()


def collect(paths: list[str]) -> list[Path]:
    """Expand directories one level; sort for a deterministic batch order."""
    found: list[Path] = []
    for raw in paths:
        path = resolve_path(raw)
        if path.is_dir():
            found.extend(
                sorted(p for p in path.iterdir() if p.is_file())
            )
        elif path.exists():
            found.append(path)
        else:
            die(f"no such path: {path}")
    return found


async def main() -> int:
    args = parse_args()
    configure_logging()

    files = collect(args.paths)
    if not files:
        die("no files found")

    mode = ExtractionMode(args.mode)

    if not args.json:
        heading(f"Ingesting {len(files)} file(s)")
        field("mode", mode.value)

    combined = IntakeResult()
    for path in files:
        result = await process_upload(path.name, path.read_bytes())
        combined.merge(result)

    async with session_scope() as session:
        report = await ingest(
            session,
            combined,
            auth_user_id=args.user,
            extraction_mode=mode,
            source_filename=files[0].name if len(files) == 1 else None,
        )
        payload = report.as_dict()

    if args.json:
        emit(payload)
        return 0

    heading("Result")
    field("batch", payload["batch_id"])
    field("queued", payload["queued"])
    field("duplicates", payload["duplicates"])
    field("rejected", payload["rejected"])

    for doc in payload["documents"]:
        marker = "dup " if doc["is_duplicate"] else "  + "
        print(f"  {marker}{doc['filename']:<34} {doc['page_count']} page(s)")
        if doc["message"]:
            print(f"        {doc['message']}")

    for rejected in payload["rejected_files"]:
        print(f"  --  {rejected['filename']:<34} {rejected['reason']}")

    if payload["queued"]:
        print("\nRun `python tools/run_worker.py --once` to process the batch.")

    # Nothing queued and nothing accepted means the run achieved nothing.
    return 0 if payload["queued"] or payload["duplicates"] else 1


if __name__ == "__main__":
    run(main)
