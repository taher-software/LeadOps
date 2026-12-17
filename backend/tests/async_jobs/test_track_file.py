"""Technical tests of app.async_jobs.track_file: parse, track_row, merge, write."""

import pytest

from app.async_jobs.track_file import (
    EXPECTED_FIELDS,
    TRACK_COLUMNS,
    TrackFileUnreadable,
    is_sent,
    merge,
    parse,
    track_row,
    write,
)
from app.globals.error import FunctionalJobError

HEADER = ",".join(TRACK_COLUMNS)


def lead(n: int) -> dict[str, str | None]:
    return {field: f"{field}-{n}" for field in EXPECTED_FIELDS}


def test_write_then_parse_round_trips_without_bom() -> None:
    rows = [track_row(lead(1), sent=True), track_row({"email": "a@b.tn", "x": "y"}, sent=False)]
    rows[0]["interested"] = 'oui, "chaud", à rappeler'

    content = write(rows)

    assert not content.startswith(b"\xef\xbb\xbf")
    assert content.decode().splitlines()[0] == HEADER
    assert parse(content) == rows


def test_track_row_keeps_expected_fields_only_and_fills_missing_ones() -> None:
    row = track_row({"email": "a@b.tn", "denomination": None, "ville": "Sousse"}, sent=False)

    assert list(row) == list(TRACK_COLUMNS)
    assert row["email"] == "a@b.tn"
    assert row["denomination"] == "" and row["sent"] == "" and row["validated"] == ""
    assert track_row(lead(1), sent=True)["sent"] == "yes"


def test_parse_accepts_a_bom_missing_optional_columns_and_drops_extra_ones() -> None:
    content = "﻿email,sent,notes\na@b.tn,YES,hello\nc@d.tn\n".encode()

    rows = parse(content)

    assert [list(row) for row in rows] == [list(TRACK_COLUMNS)] * 2
    assert (rows[0]["email"], rows[0]["sent"], rows[0]["interested"]) == ("a@b.tn", "YES", "")
    assert rows[1]["sent"] == ""
    assert is_sent(rows[0]) and not is_sent(rows[1])


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"email,interested\na@b.tn,\n",
        b"sent,denomination\nyes,x\n",
        b"email,sent\nSoci\xe9t\xe9,yes\n",
        b"\n",
        b'email,sent\na@b.tn,"yes\nc@d.tn,yes\n',
        b'email,sent\na@b.tn,"yes"x\n',
    ],
    ids=["empty", "no-sent", "no-email", "not-utf8", "blank-line", "unclosed-quote", "stray-quote"],
)
def test_unreadable_content_raises_a_functional_error_without_the_content(content: bytes) -> None:
    with pytest.raises(TrackFileUnreadable) as raised:
        parse(content)

    assert isinstance(raised.value, FunctionalJobError)
    assert "a@b.tn" not in str(raised.value) and "Soci" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_merge_keeps_existing_rows_and_appends_new_ones() -> None:
    old = track_row(lead(71), sent=True) | {"interested": "oui", "validated": "non"}
    existing = [old]
    new = [track_row(lead(1), sent=True), track_row(lead(2), sent=False)]

    merged = merge(existing, new)

    assert merged == [old, *new]
    assert existing == [old]


def test_merge_does_not_append_a_row_already_present_and_only_marks_it_sent() -> None:
    existing = [track_row(lead(1), sent=False) | {"interested": "oui"}, track_row(lead(2), sent=True)]

    merged = merge(existing, [track_row(lead(1), sent=True), track_row(lead(2), sent=False)])

    assert len(merged) == 2
    assert merged[0]["sent"] == "yes" and merged[0]["interested"] == "oui"
    assert merged[1]["sent"] == "yes"
    assert existing[0]["sent"] == ""
