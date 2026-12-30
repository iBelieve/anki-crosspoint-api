import struct
import zlib
from pathlib import Path

import pytest
from fixtures.make_fixtures import ANSWERS, CARDS, SET_ID

from anki_crosspoint_api import formats as f

FIXTURES = Path(__file__).parent / "fixtures"
DECK = f.Deck("D", None, 1, 1, 1, 1, [], [])


def card(**changes):
    values = {"card_id": 1, "deck": 0, "day": 0, "kind": 0, "question": "q", "answer": "a"}
    values |= {"next": [1, 1, 1, 1], "labels": ["", "", "", ""]}
    return f.Card(**(values | changes))


def card_file(decks, cards=(), set_id=1):
    return f.CardFile(
        set_id=set_id, created_at=0, first_day_start=0, day_count=7, learn_ahead_secs=1200, decks=decks, cards=cards
    )


# The reader's tests use copies of both files, so a change here breaks the reader.
def test_fixtures_are_current():
    assert f.write_card_file(CARDS) == (FIXTURES / "cards.bin").read_bytes()
    assert f.write_answer_log(ANSWERS) == (FIXTURES / "answers.log").read_bytes()


def test_checksum_covers_the_whole_file():
    data = bytearray(f.write_card_file(CARDS))
    stored = struct.unpack_from("<I", data, 16)[0]
    struct.pack_into("<I", data, 16, 0)
    assert stored == zlib.crc32(data)
    assert struct.unpack_from("<I", data, 12)[0] == len(data)


def test_hint_shown_is_counted_in_bytes():
    data = f.write_card_file(card_file([DECK], [card(hint="“Fé g", hint_shown_chars=3)]))
    assert struct.unpack_from("<H", data, 64 + 68 + 18)[0] == len("“Fé".encode())


def test_what_follows_a_miss_goes_behind_the_text():
    data = f.write_card_file(card_file([DECK], [card(repeats=[(9, 70000), (2, 4)]), card()]))
    offset = struct.unpack_from("<I", data, 44)[0]
    assert data[offset + 64 + 68 + 2 * 96 :] == struct.pack("<16H", 9, 0xFFFF, 2, 4, *[0] * 12)


def test_labels_keep_a_terminating_zero_and_whole_characters():
    data = f.write_card_file(card_file([DECK], [card(labels=["1234567890123", "123456789é€", "", "x"])]))
    assert struct.unpack_from("<12s12s", data, 64 + 68 + 48) == (b"12345678901\0", "123456789é".encode() + b"\0")


@pytest.mark.parametrize(
    "content",
    [
        card_file([f.Deck("A", 0, 1, 1, 1, 1, [], [])]),
        card_file([DECK], [card(deck=1)]),
        card_file([DECK], [card(answer="x" * 16385)]),
        card_file([DECK] * 65),
        card_file([DECK], [card()] * 4097),
        card_file([DECK], set_id=0),
    ],
)
def test_refuses_what_the_reader_would_reject(content):
    with pytest.raises(f.FormatError):
        f.write_card_file(content)


def test_reads_the_readers_log():
    answers, damaged = f.read_answer_log((FIXTURES / "answers.log").read_bytes())
    assert answers == [
        f.Answer(1_600_000_000_123, 1_700_000_100_000, 4321, 3, SET_ID),
        f.Answer(1_600_000_000_456, 1_700_000_300_000, 0, f.RECORD_SUSPEND_NOTE, SET_ID),
    ]
    assert damaged == 0


def test_skips_damaged_and_partial_records():
    data = bytearray(f.write_answer_log([f.Answer(i, i, 0, 3) for i in range(1, 4)]))
    data[16 + 32 + 24] ^= 1
    answers, damaged = f.read_answer_log(bytes(data) + b"partial")
    assert [a.card_id for a in answers] == [1, 3]
    assert damaged == 1


def test_an_answer_already_sent_cannot_be_undone():
    given = f.Answer(1, 1000, 0, 3)
    records = [given, f.Answer(0, 0, 0, f.RECORD_SENDING), f.Answer(1, 1000, 0, f.RECORD_UNDO)]
    assert f.read_answer_log(f.write_answer_log(records)) == ([given], 0)


def test_an_empty_log_has_no_answers():
    assert f.read_answer_log(b"") == ([], 0)


def test_refuses_a_cut_off_log():
    # The reader deletes its answers once a log is accepted.
    with pytest.raises(f.FormatError):
        f.read_answer_log(b"CFA1\x01")


@pytest.mark.parametrize("header", [b"nope" + bytes(12), b"CFA1\x02\x00\x20\x00" + bytes(8)])
def test_refuses_unknown_logs(header):
    with pytest.raises(f.FormatError):
        f.read_answer_log(header)
