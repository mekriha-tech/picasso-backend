"""CSV details import for an artist's draft artworks (issue #39).

Preview and apply both start from the raw CSV bytes and run the same planning code, so nothing
the browser says about a row is trusted. `Plan.digest` covers what the preview showed (matched
drafts, old and new values, problems); apply refuses if recomputing it gives something else.

Rows are matched to drafts by original filename (case-insensitive). A blank or missing cell keeps
the draft's current value, except that `listing_type = display` clears the price (PRD rule 8).
Values are validated by artwork_admin; money is parsed to Decimal there, never float.
"""
import csv
import hashlib
import io
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artwork import ARTWORK_SUBJECTS, Artwork, ListingType
from app.services import artwork_admin, bulk_artworks

MAX_CSV_BYTES = 512 * 1024
MAX_CSV_ROWS = 500
COLUMNS = ("filename", *bulk_artworks.GRID_FIELDS)

NOT_UTF8 = "The file is not readable text. Save it as “CSV UTF-8” and upload it again."
UNKNOWN_FILENAME = "No draft of this artist was uploaded with this filename."
AMBIGUOUS_FILENAME = (
    "More than one draft was uploaded with this filename. Edit these in the review grid."
)
REPEATED_FILENAME = "This filename appears more than once in the file, so none of its rows is used."


class CsvError(Exception):
    """The file as a whole is unusable; the message is shown to the admin."""


@dataclass
class PlanRow:
    line: int
    filename: str
    cells: dict
    artwork_id: uuid.UUID | None = None
    title: str = ""
    changes: list[tuple[str, str, str]] = field(default_factory=list)  # field, old, new
    problems: list[str] = field(default_factory=list)

    @property
    def will_apply(self) -> bool:
        return not self.problems and bool(self.changes)


@dataclass
class Plan:
    rows: list[PlanRow]
    digest: str


def parse_csv(data: bytes) -> list[tuple[int, dict, list[str]]]:
    """[(line number, {column: stripped cell}, problems)] for every non-blank row."""
    if len(data) > MAX_CSV_BYTES:
        raise CsvError("The file is too large. The maximum is 512 KB.")
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvError(NOT_UTF8)
    if "\x00" in content:
        raise CsvError(NOT_UTF8)
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    if not content.strip():
        raise CsvError("The file is empty.")

    reader = csv.reader(io.StringIO(content), strict=True)
    rows = []
    try:
        header = [h.strip().lower() for h in next(reader)]
        while header and not header[-1]:  # spreadsheets often export trailing empty columns
            header.pop()
        unknown = [h for h in header if h not in COLUMNS]
        if unknown:
            raise CsvError(
                f"Unknown column: {', '.join(repr(h) for h in unknown)}. "
                f"Allowed columns: {', '.join(COLUMNS)}."
            )
        if len(set(header)) != len(header):
            raise CsvError("A column appears more than once in the header row.")
        if "filename" not in header:
            raise CsvError("The header row needs a filename column (comma-separated).")
        for record in reader:
            if not any(c.strip() for c in record):
                continue
            problems = []
            if any(c.strip() for c in record[len(header):]):
                problems.append(
                    "This row has more values than there are columns "
                    "(is a value with a comma missing its quotes?)."
                )
            cells = {name: "" for name in header}
            cells.update((name, value.strip()) for name, value in zip(header, record))
            rows.append((reader.line_num, cells, problems))
            if len(rows) > MAX_CSV_ROWS:
                raise CsvError(f"The file can have at most {MAX_CSV_ROWS} rows.")
    except csv.Error:
        raise CsvError(f"The file could not be read as CSV (near line {reader.line_num}).")
    if not rows:
        raise CsvError("The file has no rows below the header.")
    return rows


def merge_values(artwork: Artwork, cells: dict) -> dict:
    """The draft's current values overlaid with the row's non-blank cells."""
    values = artwork_admin.form_values(artwork)
    for name in bulk_artworks.GRID_FIELDS:
        if cells.get(name):
            values[name] = cells[name]
    values["listing_type"] = values["listing_type"].lower()
    by_folded = {s.casefold(): s for s in ARTWORK_SUBJECTS}  # spreadsheets vary the case
    values["subject"] = by_folded.get(values["subject"].casefold(), values["subject"])
    if values["listing_type"] == ListingType.display.value and not cells.get("price"):
        values["price"] = ""
    return values


def _changes(artwork: Artwork, clean: dict) -> list[tuple[str, str, str]]:
    changes = []
    for name in bulk_artworks.GRID_FIELDS:
        old, new = getattr(artwork, name), clean[name]
        if name == "listing_type":
            old, new = old.value, new.value
        if old != new:
            changes.append((name, "" if old is None else str(old), "" if new is None else str(new)))
    return changes


async def build_plan(db: AsyncSession, artist_id: uuid.UUID, data: bytes) -> Plan:
    """Reads only: nothing is written."""
    parsed = parse_csv(data)
    drafts: dict[str, list[Artwork]] = {}
    for artwork, _ in await bulk_artworks.list_drafts(db, artist_id):
        if artwork.original_filename:
            key = bulk_artworks.filename_key(artwork.original_filename)
            drafts.setdefault(key, []).append(artwork)
    counts = Counter(bulk_artworks.filename_key(cells["filename"]) for _, cells, _ in parsed)

    rows = []
    for line, cells, problems in parsed:
        row = PlanRow(line, cells["filename"], cells, problems=list(problems))
        rows.append(row)
        key = bulk_artworks.filename_key(row.filename)
        matches = drafts.get(key, [])
        if not key:
            row.problems.append("This row has no filename.")
        elif counts[key] > 1:
            row.problems.append(REPEATED_FILENAME)
        elif not matches:
            row.problems.append(UNKNOWN_FILENAME)
        elif len(matches) > 1:
            row.problems.append(AMBIGUOUS_FILENAME)
        if len(matches) != 1:
            continue
        artwork = matches[0]
        row.artwork_id, row.title = artwork.id, artwork.title
        if row.problems:
            continue
        try:
            clean = await artwork_admin.clean_artwork_form(
                db, merge_values(artwork, cells), existing=artwork
            )
        except artwork_admin.ArtworkValidationError as exc:
            row.problems.extend(f"{name}: {message}" for name, message in exc.errors.items())
            continue
        row.changes = _changes(artwork, clean)

    snapshot = [[r.line, str(r.artwork_id), r.changes, r.problems] for r in rows]
    digest = hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()
    return Plan(rows, digest)


async def apply_plan(db: AsyncSession, artist_id: uuid.UUID, plan: Plan) -> list[PlanRow]:
    """Writes the applicable rows, each locked and validated again. Returns the updated rows;
    a row that can no longer be written gets a problem instead."""
    updated = []
    for row in plan.rows:
        if not row.will_apply:
            continue
        artwork = await bulk_artworks.lock_draft(db, artist_id, row.artwork_id)
        if artwork is None:
            await db.rollback()
            row.problems.append(bulk_artworks.NOT_A_DRAFT)
            continue
        try:
            await artwork_admin.update_artwork(db, artwork, merge_values(artwork, row.cells))
        except artwork_admin.ArtworkValidationError as exc:
            await db.rollback()
            row.problems.extend(exc.errors.values())
            continue
        updated.append(row)
    return updated
