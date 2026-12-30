"""Writes the files that crosspoint-reader's test/flashcards/fixtures must match."""

import sys
from pathlib import Path

from anki_crosspoint_api import formats as f

SET_ID = 0x12345678
CARDS = f.CardFile(
    set_id=SET_ID,
    created_at=1_700_000_050,
    first_day_start=1_700_000_000,
    day_count=7,
    learn_ahead_secs=1200,
    decks=[
        f.Deck("Memory", None, 20, 200, 20, 200, [60, 600], [600]),
        f.Deck("Verses", 0, 2, 100, 5, 150, [60, 600], [600], bury_reviews=True),
    ],
    cards=[
        f.Card(
            card_id=1_600_000_000_123,
            deck=1,
            day=3,
            kind=f.KIND_REVIEW,
            question="Example 1:1",
            answer="The <b>quick</b> brown fox,<br/>it\u2019s said, jumps.",
            hint="Tqbf,\nisj.",
            hint_shown_chars=3,
            hint_on_request=True,
            next=[-600, 9, 17, 31],
            labels=["10m", "9d", "17d", "1mo"],
            suspended_by_again=True,
            repeats=[(17, 31), (2, 4), (1, 2), (1, 2)],
        ),
        f.Card(
            card_id=1_600_000_000_456,
            deck=0,
            day=0,
            kind=f.KIND_LEARNING,
            question="Question",
            answer="Answer",
            next=[-60, -600, 1, 4],
            labels=["<1m", "<10m", "1d", "4d"],
            due_at=1_700_000_500,
            steps_left=1,
            note=1,
            flagged=True,
        ),
    ],
)
ANSWERS = [
    f.Answer(1_600_000_000_123, 1_700_000_100_000, 4321, 3, SET_ID),
    f.Answer(1_600_000_000_456, 1_700_000_200_000, 1234, 1, SET_ID),
    f.Answer(1_600_000_000_456, 1_700_000_200_000, 1234, f.RECORD_UNDO, SET_ID),
    f.Answer(1_600_000_000_456, 1_700_000_300_000, 0, f.RECORD_SUSPEND_NOTE, SET_ID),
    f.Answer(0, 0, 0, f.RECORD_SENDING, 0),
]

if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent)
    (out / "cards.bin").write_bytes(f.write_card_file(CARDS))
    (out / "answers.log").write_bytes(f.write_answer_log(ANSWERS))
