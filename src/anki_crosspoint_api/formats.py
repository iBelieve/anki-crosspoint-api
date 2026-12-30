"""The two binary files shared with the reader.

The contract is docs/flashcard-formats.md in iBelieve/crosspoint-reader. Change
both sides and the version together.
"""

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field

from .content import Content

CARD_FILE_VERSION = 1
ANSWER_LOG_VERSION = 1

MAX_DECKS = 64
MAX_CARDS = 4096
MAX_TEXT_BYTES = 16384
MAX_STEPS = 6
REPEAT_MISSES = 4  # a card file tells what follows after 0 to 3 times Again
NO_DECK = 0xFFFF

KIND_NEW, KIND_LEARNING, KIND_REVIEW, KIND_RELEARNING = range(4)
FILE_FLAG_NEW_IGNORES_REVIEW_LIMIT = 1
FLAG_HINT_ON_REQUEST = 1
FLAG_ANSWER_REPLACES_QUESTION = 2
FLAG_FLAGGED = 4
FLAG_MARKED = 8
FLAG_SUSPENDED_BY_AGAIN = 16
DECK_FLAG_BURY_NEW, DECK_FLAG_BURY_REVIEWS, DECK_FLAG_BURY_INTERDAY_LEARNING = 1, 2, 4

_HEADER = struct.Struct("<4sHHIIIIIIIIBB2xI16x")
_DECK = struct.Struct("<IHHHHHHBBH6I6I")
_CARD = struct.Struct("<qIHHHHHBBIBBH4i12s12s12s12s")
_REPEATS = struct.Struct(f"<{2 * REPEAT_MISSES}H")
_LOG_HEADER = struct.Struct("<4sHH8x")
_ANSWER = struct.Struct("<qqIIB3xI")
_CRC_OFFSET = 16

RECORD_UNDO = 0
RECORD_SENDING = 5  # written before an upload; only the reader needs it
RECORD_BURY_CARD, RECORD_BURY_NOTE, RECORD_SUSPEND_CARD, RECORD_SUSPEND_NOTE = range(6, 10)
RECORD_FLAG_CARD, RECORD_UNFLAG_CARD, RECORD_MARK_NOTE, RECORD_UNMARK_NOTE = range(10, 14)

assert _HEADER.size == 64
assert _DECK.size == 68
assert _CARD.size == 96
assert _REPEATS.size == 16
assert _LOG_HEADER.size == 16
assert _ANSWER.size == 32


class FormatError(ValueError):
    """The data does not follow the format."""


@dataclass(frozen=True)
class Deck:
    name: str
    parent: int | None
    new_per_day: int
    reviews_per_day: int
    new_first_day: int
    reviews_first_day: int
    learn_steps: Sequence[int]
    relearn_steps: Sequence[int]
    # Which other cards of a note Anki buries for the day once one is answered.
    bury_new: bool = False
    bury_reviews: bool = False
    bury_interday_learning: bool = False


@dataclass(frozen=True)
class Card:
    card_id: int
    deck: int
    day: int
    kind: int
    question: str
    answer: str
    next: Sequence[int]
    labels: Sequence[str]
    hint: str = ""
    hint_shown_chars: int = 0
    hint_on_request: bool = False
    answer_replaces_question: bool = False
    due_at: int = 0
    steps_left: int = 0
    note: int = 0  # the same for cards of one note
    flagged: bool = False
    marked: bool = False
    suspended_by_again: bool = False  # as a leech
    # Days until the card returns after Good and after Easy on its last step, for each
    # number of times Again before it; 0 if unknown.
    repeats: Sequence[tuple[int, int]] = ()


@dataclass(frozen=True, kw_only=True)
class CardFile:
    set_id: int
    created_at: int
    first_day_start: int
    day_count: int
    learn_ahead_secs: int
    new_ignores_review_limit: bool = False
    decks: Sequence[Deck] = field(default_factory=list)
    cards: Sequence[Card] = field(default_factory=list)


@dataclass(frozen=True)
class Answer:
    card_id: int
    answered_at_ms: int
    taken_ms: int
    rating: int  # 1 to 4, or one of the RECORD_ numbers
    set_id: int = 0


def _text(value: str) -> bytes:
    data = value.encode()
    if len(data) > MAX_TEXT_BYTES:
        raise FormatError(f"text of {len(data)} bytes is over {MAX_TEXT_BYTES}")
    return data


def text_fits(card: Card | Content) -> bool:
    return all(len(text.encode()) <= MAX_TEXT_BYTES for text in (card.question, card.answer, card.hint))


def _u16(value: int) -> int:
    return max(0, min(value, 0xFFFF))


def _label(value: str) -> bytes:
    """Cut to 11 bytes, so the reader always finds a terminating zero."""
    return value.encode()[:11].decode(errors="ignore").encode()


def _steps(steps: Sequence[int]) -> list[int]:
    kept = list(steps[:MAX_STEPS])
    return kept + [0] * (MAX_STEPS - len(kept))


def write_card_file(content: CardFile) -> bytes:
    if len(content.decks) > MAX_DECKS or len(content.cards) > MAX_CARDS:
        raise FormatError(f"{len(content.decks)} decks and {len(content.cards)} cards are too many")
    if not 0 < content.set_id <= 0xFFFFFFFF:
        raise FormatError("set_id must be a nonzero 32-bit number")

    text = bytearray()
    decks = bytearray()
    for index, deck in enumerate(content.decks):
        if deck.parent is not None and not 0 <= deck.parent < index:
            raise FormatError(f"deck {deck.name!r} comes before its parent")
        name = _text(deck.name)
        decks += _DECK.pack(
            len(text),
            len(name),
            NO_DECK if deck.parent is None else deck.parent,
            _u16(deck.new_per_day),
            _u16(deck.reviews_per_day),
            _u16(deck.new_first_day),
            _u16(deck.reviews_first_day),
            min(len(deck.learn_steps), MAX_STEPS),
            min(len(deck.relearn_steps), MAX_STEPS),
            DECK_FLAG_BURY_NEW * deck.bury_new
            | DECK_FLAG_BURY_REVIEWS * deck.bury_reviews
            | DECK_FLAG_BURY_INTERDAY_LEARNING * deck.bury_interday_learning,
            *_steps(deck.learn_steps),
            *_steps(deck.relearn_steps),
        )
        text += name

    cards = bytearray()
    for card in content.cards:
        if not 0 <= card.deck < len(content.decks):
            raise FormatError(f"card {card.card_id} has no deck")
        question, answer, hint = _text(card.question), _text(card.answer), _text(card.hint)
        flags = FLAG_HINT_ON_REQUEST * card.hint_on_request
        flags |= FLAG_ANSWER_REPLACES_QUESTION * card.answer_replaces_question
        flags |= FLAG_FLAGGED * card.flagged | FLAG_MARKED * card.marked
        flags |= FLAG_SUSPENDED_BY_AGAIN * card.suspended_by_again
        cards += _CARD.pack(
            card.card_id,
            len(text),
            len(question),
            len(answer),
            len(hint),
            len(card.hint[: card.hint_shown_chars].encode()),
            card.deck,
            card.day,
            card.kind,
            card.due_at,
            min(card.steps_left, 0xFF),
            flags,
            card.note,
            *card.next,
            *(_label(label) for label in card.labels),
        )
        text += question + answer + hint

    repeats_offset = len(text)
    for card in content.cards:
        days = [_u16(value) for pair in card.repeats[:REPEAT_MISSES] for value in pair]
        text += _REPEATS.pack(*days, *[0] * (2 * REPEAT_MISSES - len(days)))

    size = _HEADER.size + len(decks) + len(cards) + len(text)
    header = _HEADER.pack(
        b"CFC1",
        CARD_FILE_VERSION,
        len(content.decks),
        len(content.cards),
        size,
        0,
        content.set_id,
        content.created_at,
        content.first_day_start,
        content.learn_ahead_secs,
        len(text),
        content.day_count,
        FILE_FLAG_NEW_IGNORES_REVIEW_LIMIT * content.new_ignores_review_limit,
        repeats_offset if content.cards else 0,
    )
    out = bytearray(header + decks + cards + text)
    struct.pack_into("<I", out, _CRC_OFFSET, zlib.crc32(out))
    return bytes(out)


def read_answer_log(data: bytes) -> tuple[list[Answer], int]:
    """The answers not taken back, in the order given, and how many records were damaged."""
    if not data:
        return [], 0
    if len(data) < _LOG_HEADER.size:
        raise FormatError("the answer log was cut short")
    magic, version, record_bytes = _LOG_HEADER.unpack_from(data)
    if magic != b"CFA1":
        raise FormatError("not an answer log")
    if version != ANSWER_LOG_VERSION or record_bytes != _ANSWER.size:
        raise FormatError(f"answer log version {version} is not supported")

    answers: list[Answer] = []
    sent = damaged = 0
    end = len(data) - (len(data) - _LOG_HEADER.size) % _ANSWER.size
    for offset in range(_LOG_HEADER.size, end, _ANSWER.size):
        card_id, answered_at_ms, set_id, taken_ms, rating, crc = _ANSWER.unpack_from(data, offset)
        if crc != zlib.crc32(data[offset : offset + _ANSWER.size - 4]) or rating > RECORD_UNMARK_NOTE:
            damaged += 1
        elif rating == RECORD_SENDING:
            sent = len(answers)
        elif rating != RECORD_UNDO:
            answers.append(Answer(card_id, answered_at_ms, taken_ms, rating, set_id))
        else:
            key = (card_id, answered_at_ms, set_id)
            for i in reversed(range(sent, len(answers))):
                if (answers[i].card_id, answers[i].answered_at_ms, answers[i].set_id) == key:
                    del answers[i]
                    break
    return answers, damaged


def write_answer_log(records: Sequence[Answer]) -> bytes:
    """What the reader writes. Used by tests and tools."""
    out = bytearray(_LOG_HEADER.pack(b"CFA1", ANSWER_LOG_VERSION, _ANSWER.size))
    for r in records:
        body = _ANSWER.pack(r.card_id, r.answered_at_ms, r.set_id, r.taken_ms, r.rating, 0)[:-4]
        out += body + struct.pack("<I", zlib.crc32(body))
    return bytes(out)
