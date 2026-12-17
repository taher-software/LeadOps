"""
The track file `track_prospection.csv`: who was already emailed, across every leads file.

It is the only record of the invitations sent: one row per lead processed, whatever its source
file, with the expected fields of the lead then three tracking columns.

Columns, always all of them and in this order (`TRACK_COLUMNS`): ident, denomination, activite,
telephone, gouvernorat, responsable, email, telephone_detail, url (`EXPECTED_FIELDS`, empty when
the source lacks one), then `sent`, `interested`, `validated`. A column outside this list never
appears in a written file. `sent` is `yes` when the invitation was accepted by the provider, empty
otherwise; `interested` and `validated` are filled by hand and never changed by the app.

    rows = parse(content)                                   # raises TrackFileUnreadable
    new = [track_row(lead, sent=accepted) for lead, accepted in processed]
    content = write(merge(rows, new))

Reading accepts UTF-8 with or without a BOM and is strict: a malformed CSV (an unclosed or
stray double quote included) is refused rather than read into merged cells, since the file is
rewritten in full after each batch. Writing is UTF-8 without a BOM. This module does no
I/O and logs nothing: Drive access is the caller's.
"""

import csv
import io
from collections.abc import Iterable, Mapping

from ..globals.error import FunctionalJobError

TRACK_FILE_NAME = "track_prospection.csv"
TRACK_MIME_TYPE = "text/csv"

EXPECTED_FIELDS: tuple[str, ...] = (
    "ident",
    "denomination",
    "activite",
    "telephone",
    "gouvernorat",
    "responsable",
    "email",
    "telephone_detail",
    "url",
)
SENT = "sent"
INTERESTED = "interested"
VALIDATED = "validated"
TRACKING_COLUMNS: tuple[str, ...] = (SENT, INTERESTED, VALIDATED)
TRACK_COLUMNS: tuple[str, ...] = (*EXPECTED_FIELDS, *TRACKING_COLUMNS)
# Columns without which a track file cannot be used: who it is, and whether it was emailed.
REQUIRED_TRACK_COLUMNS: tuple[str, ...] = ("email", SENT)
SENT_YES = "yes"

# One row of the track file: every column of TRACK_COLUMNS, "" when empty.
type TrackRow = dict[str, str]


class TrackFileUnreadable(FunctionalJobError):
    """The track file cannot be read: not UTF-8, not a CSV, empty, or no `email` / `sent` column.

    The message never holds the content of the file.
    """


class TrackFileNotWritable(FunctionalJobError):
    """The Drive account cannot write the track file: shared as read-only, or storage full.

    The message never holds the content of the file.
    """


class TrackFileConflict(FunctionalJobError):
    """Two or more files named `track_prospection.csv` in the folder: which one is right is unknown.

    None of them is read or written; a person merges them into one.
    """

    def __init__(self, count: int) -> None:
        super().__init__(
            f"{count} files named {TRACK_FILE_NAME} are in the Drive folder: merge them into one"
        )
        self.count = count


def parse(content: bytes) -> list[TrackRow]:
    """Read a track file into rows of `TRACK_COLUMNS`, in file order.

    UTF-8, a BOM is accepted, comma separated, parsed strictly (an unclosed or stray double
    quote is an error, never a value running over the next rows). A column outside
    `TRACK_COLUMNS` is dropped; a column of `TRACK_COLUMNS` missing from the file (other than
    `email` and `sent`) and a short row give empty values. Values are kept exactly as they are (no trimming).

    Raises:
        TrackFileUnreadable: If the content is empty, not UTF-8, not a readable CSV, or has no
            `email` or no `sent` column.
    """
    if not content:
        raise TrackFileUnreadable("The track file is empty")
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
        header = list(reader.fieldnames or [])
        rows = [{column: row.get(column) or "" for column in TRACK_COLUMNS} for row in reader]
    except (UnicodeDecodeError, csv.Error):
        rows = None
    # Raised out of the `except`: a decoding error holds a part of the file.
    if rows is None:
        raise TrackFileUnreadable("The track file is not a readable CSV file encoded in UTF-8")

    missing = [column for column in REQUIRED_TRACK_COLUMNS if column not in header]
    if missing:
        raise TrackFileUnreadable(f"The track file has no column: {', '.join(missing)}")
    return rows


def track_row(lead: Mapping[str, str | None], *, sent: bool) -> TrackRow:
    """The track row of a lead of a source file.

    Args:
        lead: The lead's values by column; only `EXPECTED_FIELDS` are kept, a missing or None
            value becomes empty.
        sent: True when the invitation was accepted by the provider.

    Returns:
        TrackRow: Every expected field, `sent` = `yes` or empty, `interested` and `validated`
        empty.
    """
    return {
        **{field: lead.get(field) or "" for field in EXPECTED_FIELDS},
        SENT: SENT_YES if sent else "",
        INTERESTED: "",
        VALIDATED: "",
    }


def is_sent(row: Mapping[str, str]) -> bool:
    """True when the row's `sent` is `yes`, whatever its case and surrounding spaces."""
    return (row.get(SENT) or "").strip().lower() == SENT_YES


def merge(existing: Iterable[TrackRow], new: Iterable[TrackRow]) -> list[TrackRow]:
    """The rows of the track file after a batch: the existing rows, then the new ones.

    Existing rows are kept as they are and in their order (manual `interested` and `validated`
    included). A new row whose expected fields are all equal to those of a row already there
    (a retry or a relaunch of the same lead) is not appended again; when that new row is sent,
    the row already there gets `sent` = `yes` (its `sent` only ever goes from empty to `yes`).
    The arguments are not modified.
    """
    merged = [dict(row) for row in existing]
    position: dict[tuple[str, ...], int] = {}
    for index, row in enumerate(merged):
        position.setdefault(_identity(row), index)
    for row in new:
        key = _identity(row)
        if key not in position:
            position[key] = len(merged)
            merged.append(dict(row))
        elif is_sent(row) and not is_sent(merged[position[key]]):
            merged[position[key]][SENT] = SENT_YES
    return merged


def write(rows: Iterable[Mapping[str, str]]) -> bytes:
    """The content of the track file: UTF-8 without BOM, header `TRACK_COLUMNS`, one line per row.

    A column outside `TRACK_COLUMNS` is dropped, a missing one is written empty.
    """
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=TRACK_COLUMNS, restval="", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def _identity(row: Mapping[str, str]) -> tuple[str, ...]:
    """What makes two track rows the same lead: the values of every expected field."""
    return tuple(row.get(field) or "" for field in EXPECTED_FIELDS)
