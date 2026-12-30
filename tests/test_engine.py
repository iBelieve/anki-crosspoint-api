"""The engine against the real Anki backend and sync server, with made-up cards."""

import os
import sqlite3
import struct
import time
from types import SimpleNamespace
from unittest.mock import ANY

import pytest
from anki.collection import Collection
from anki.errors import DBError, InvalidInput
from anki.sync_pb2 import SyncCollectionResponse
from conftest import PASSWORD, USER

from anki_crosspoint_api import engine as engine_module
from anki_crosspoint_api import formats as f
from anki_crosspoint_api.config import CardLayout, Config, HintRule, SyncServer
from anki_crosspoint_api.engine import Engine, EngineError, _next_states

DAY = 86400
CARD = struct.Struct("<qIHHHHHBBIBBH4i12s12s12s12s")


class Desktop:
    """Anki on a computer, syncing with the same server."""

    def __init__(self, path, url, clock):
        # Due dates count from the day the collection was made.
        with clock.at(time.time() - 100 * DAY):
            self.col = Collection(str(path))
        self.url = url
        self.clock = clock

    def add(self, front, back="back", deck="Memory::Verses", days_ago=0):
        with self.clock.at(time.time() - days_ago * DAY):
            note = self.col.new_note(self.col.models.by_name("Basic"))
            note["Front"], note["Back"] = front, back
            self.col.add_note(note, self.col.decks.id(deck))
            return note.card_ids()[0]

    def answer(self, card_id, rating, at):
        with self.clock.at(at):
            self.col.sched.get_queued_cards()
            states = self.col._backend.get_scheduling_states(card_id)
            self.col.db.execute("update cards set id = id where 0")  # drops the queue
            card = self.col.get_card(card_id)
            card.start_timer()
            answer = self.col.sched.build_answer(card=card, states=states, rating=rating - 1)
            assert _next_states(states)[rating - 1] == answer.new_state
            answer.answered_at_millis = int(at * 1000)
            answer.milliseconds_taken = 4000
            self.col.sched.answer_card(answer)

    def sync(self, upload=False):
        auth = self.col.sync_login(USER, PASSWORD, self.url)
        required = self.col.sync_collection(auth, False).required
        if required in (SyncCollectionResponse.NO_CHANGES, SyncCollectionResponse.NORMAL_SYNC):
            return
        self.col.close_for_full_sync()
        self.col.full_upload_or_download(auth=auth, server_usn=None, upload=upload)
        self.col.reopen(after_full_sync=True)

    def schedule(self, card_id):
        return self.col.db.first(
            "select type, queue, due, ivl, factor, reps, lapses, left, data from cards where id = ?", card_id
        )

    def history(self, card_id):
        return self.col.db.all(
            "select id, ease, ivl, lastIvl, time, type from revlog where cid = ? order by id", card_id
        )


@pytest.fixture
def desktop(tmp_path, sync_url, clock):
    desktop = Desktop(tmp_path / "desktop.anki2", sync_url, clock)
    desktop.col.set_config("fsrs", True)
    with clock.at(time.time() - 100 * DAY):
        desktop.col.decks.id("Memory::Verses")
    yield desktop
    desktop.col.close()


@pytest.fixture
def make_engine(tmp_path, sync_url, clock):
    def make(decks=("Memory",), days=7, layouts=None):
        data = tmp_path / "data"
        data.mkdir(exist_ok=True)
        config = Config(SyncServer(sync_url, USER, PASSWORD), decks, days, layouts or {})
        return Engine(data, config, clock)

    return make


def review_card(desktop, front, days_ago=20):
    """A card answered Good three times, so that it is in review."""
    card_id = desktop.add(front, days_ago=days_ago + 5)
    start = time.time() - days_ago * DAY
    desktop.answer(card_id, 3, start)
    desktop.answer(card_id, 3, start + 700)
    desktop.answer(card_id, 3, start + 3 * DAY)
    return card_id


def answer(card_id, rating, at):
    return f.Answer(card_id, int(at * 1000), 4000, rating)


def read_cards(data):
    deck_count, card_count = struct.unpack_from("<HI", data, 6)
    cards_at = 64 + 68 * deck_count
    text_at = cards_at + 96 * card_count
    text = lambda offset, length: data[text_at + offset : text_at + offset + length].decode()  # noqa: E731
    decks = []
    for i in range(deck_count):
        name_at, name_len, parent, *limits = struct.unpack_from("<IHHHHHH", data, 64 + 68 * i)
        decks.append((text(name_at, name_len), parent, *limits))
    cards = []
    for i in range(card_count):
        v = CARD.unpack_from(data, cards_at + 96 * i)
        cards.append(
            {
                "id": v[0], "question": text(v[1], v[2]), "answer": text(v[1] + v[2], v[3]),
                "hint": text(v[1] + v[2] + v[3], v[4]), "shown": v[5], "deck": v[6], "day": v[7], "kind": v[8],
                "due_at": v[9], "steps_left": v[10], "flags": v[11], "note": v[12], "next": v[13:17],
                "labels": [label.rstrip(b"\0").decode() for label in v[17:]],
            }
        )  # fmt: skip
    return decks, cards


def read_repeats(data):
    """By card id: the days after Good and Easy, for 0 to 3 times Again before."""
    deck_count, card_count, offset = *struct.unpack_from("<HI", data, 6), *struct.unpack_from("<I", data, 44)
    cards_at = 64 + 68 * deck_count
    table = struct.iter_unpack("<8H", data[cards_at + 96 * card_count + offset :])
    ids = [CARD.unpack_from(data, cards_at + 96 * i)[0] for i in range(card_count)]
    return {card_id: list(zip(row[::2], row[1::2], strict=True)) for card_id, row in zip(ids, table, strict=True)}


@pytest.mark.parametrize("fsrs", [True, False])
@pytest.mark.parametrize("kind", ["review", "new"])
def test_the_days_after_a_miss_are_those_of_anki(desktop, make_engine, clock, kind, fsrs):
    col = desktop.col
    col.set_config("fsrs", fsrs)
    cards = [
        review_card(desktop, str(i), days_ago=60) if kind == "review" else desktop.add(str(i), days_ago=3)
        for i in range(4)
    ]
    desktop.sync(upload=True)
    repeats = read_repeats(make_engine().build_cards())
    # The learning steps are 1 and 10 minutes, and there is one of 10 minutes after a miss.
    goods = 0 if kind == "review" else 1
    start = day_start(desktop) + 3600
    for misses, card in enumerate(cards):
        for i in range(misses):
            desktop.answer(card, 1, start + i * 660)
        for i in range(goods):
            desktop.answer(card, 3, start + (misses + i) * 660)
        with clock.at(start + 3000):
            states = col._backend.get_scheduling_states(card)
        shown = states.good.normal.review.scheduled_days, states.easy.normal.review.scheduled_days
        assert shown[0] > 0
        assert repeats[card][misses] == shown


def test_trying_the_coming_answers_changes_nothing_else(desktop, make_engine, monkeypatch):
    col = desktop.col
    set_limits(desktop, 3, reviews=4)
    config = col.decks.config_dict_for_deck_id(col.decks.id("Memory"))
    config["new"]["bury"] = config["rev"]["bury"] = True
    config["lapse"]["leechFails"] = 1
    col.decks.update_config(config)
    for i in range(8):
        review_card(desktop, f"r{i}")
        note = col.new_note(col.models.by_name("Basic (and reversed card)"))
        note["Front"], note["Back"] = f"text {i}", f"reference {i}"
        col.add_note(note, col.decks.id("Memory::Verses"))
    desktop.sync(upload=True)
    data = make_engine().build_cards()
    assert any(pair[0] for row in read_repeats(data).values() for pair in row)
    monkeypatch.setattr(Engine, "_repeats", lambda *_: [])
    assert read_cards(make_engine().build_cards()) == read_cards(data)


@pytest.mark.parametrize("steps", [[10.0, 1440.0], [1.0] * 7])
def test_no_days_for_steps_that_the_trial_or_the_reader_cannot_follow(desktop, make_engine, steps):
    config = set_limits(desktop, 20)
    config["new"]["delays"] = steps
    desktop.col.decks.update_config(config)
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    assert read_repeats(make_engine().build_cards()) == {card: [(0, 0)] * 4}


def test_steps_taken_away_since_are_not_tried(desktop, make_engine):
    config = set_limits(desktop, 20)
    config["new"]["delays"] = [1.0, 10.0, 60.0]
    desktop.col.decks.update_config(config)
    cards = [desktop.add(str(i), days_ago=3) for i in range(2)]
    desktop.answer(cards[0], 1, just_now(desktop))
    config["new"]["delays"] = [10.0]
    desktop.col.decks.update_config(config)
    desktop.sync(upload=True)
    data = make_engine().build_cards()
    after_good = {card["id"]: card["next"][2] for card in read_cards(data)[1]}
    assert after_good[cards[0]] > 0
    assert read_repeats(data)[cards[0]][0][0] == after_good[cards[0]]


@pytest.mark.parametrize("steps", [[10.0], []])
def test_a_leech_is_told_beside_a_damaged_sibling(desktop, make_engine, steps):
    config = set_limits(desktop, 20)
    config["lapse"]["delays"] = steps
    config["rev"]["bury"], config["lapse"]["leechFails"], config["lapse"]["leechAction"] = True, 4, 0
    desktop.col.decks.update_config(config)
    first, second = add_pair(desktop)
    desktop.col.set_deck([second], desktop.col.decks.id("Other"))
    desktop.col.sched.set_due_date([first, second], "0")
    desktop.col.db.execute("update cards set lapses = 3 where id = ?", first)
    desktop.sync(upload=True)
    engine = make_engine()
    engine.build_cards()
    with sqlite3.connect(engine._path) as db:
        db.execute("update cards set ivl = -5 where id = ?", (second,))
    assert [card["flags"] for card in read_cards(engine.build_cards())[1]] == [f.FLAG_SUSPENDED_BY_AGAIN]


def test_a_refused_trial_answer_only_hides_the_days(desktop, make_engine, monkeypatch):
    card = review_card(desktop, "r", days_ago=60)
    desktop.sync(upload=True)

    def refuse(*_):
        raise InvalidInput("card was modified", None, None, None)

    monkeypatch.setattr("anki._backend.RustBackend.answer_card", refuse)
    assert read_repeats(make_engine().build_cards()) == {card: [ANY] + [(0, 0)] * 3}


@pytest.mark.parametrize("suspends", [True, False])
def test_the_reader_learns_which_miss_makes_a_leech(desktop, make_engine, suspends):
    config = set_limits(desktop, 20)
    config["lapse"]["leechFails"], config["lapse"]["leechAction"] = 4, 0 if suspends else 1
    desktop.col.decks.update_config(config)
    leech, other = review_card(desktop, "l", days_ago=60), review_card(desktop, "o", days_ago=60)
    desktop.col.db.execute("update cards set lapses = 3 where id = ?", leech)
    desktop.sync(upload=True)
    data = make_engine().build_cards()
    flags = {card["id"]: card["flags"] & f.FLAG_SUSPENDED_BY_AGAIN for card in read_cards(data)[1]}
    assert flags == {leech: f.FLAG_SUSPENDED_BY_AGAIN * suspends, other: 0}
    assert (read_repeats(data)[leech][1] == (0, 0)) == suspends
    make_engine().replay_answers([answer(leech, 1, just_now(desktop))])
    desktop.sync()
    assert (desktop.schedule(leech)[1] == -1) == suspends


@pytest.mark.parametrize("steps", [[], [10.0]])
def test_an_interval_after_the_steps_can_be_unknown(desktop, make_engine, steps):
    """Without steps left, FSRS can bring a card back on the same day."""
    config = set_limits(desktop, 20)
    config["new"]["delays"] = steps
    desktop.col.decks.update_config(config)
    desktop.col.set_config("fsrsShortTermWithStepsEnabled", True)
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    data = make_engine().build_cards()
    after_good = read_cards(data)[1][0]["next"][2]
    assert read_repeats(data)[card][0][0] == max(0, after_good)


def test_a_damaged_sibling_only_hides_the_days(desktop, make_engine, caplog):
    """The first answer does not touch it, but the next one, on a learning card, would bury it."""
    config = set_limits(desktop, 20)
    config["new"]["bury"], config["rev"]["bury"] = False, True
    desktop.col.decks.update_config(config)
    first, second = add_pair(desktop)
    desktop.col.set_deck([second], desktop.col.decks.id("Other"))
    desktop.col.sched.set_due_date([second], "0")
    desktop.sync(upload=True)
    engine = make_engine()
    engine.build_cards()
    with sqlite3.connect(engine._path) as db:
        db.execute("update cards set ivl = -5 where id = ?", (second,))
    data = engine.build_cards()
    assert "cannot tell what follows a miss" in caplog.text
    assert list(read_repeats(data)) == [first]
    assert read_repeats(data)[first][2:] == [(0, 0), (0, 0)]


# Answers


def test_late_answers_match_the_same_answers_given_in_anki(desktop, make_engine, tmp_path, clock):
    cards = [review_card(desktop, f"r{i}") for i in range(8)] + [desktop.add(f"n{i}", days_ago=9) for i in range(8)]
    desktop.sync(upload=True)
    now = time.time()
    given = [(card, 1 + i % 4, now - 2 * DAY + i * 10) for i, card in enumerate(cards)]
    given += [(card, 3, now - 2 * DAY + 1000 + i * 10) for i, card in enumerate(cards)]
    given += [(card, 1 + i % 4, now - DAY + i * 10) for i, card in enumerate(cards)]

    result = make_engine().replay_answers([answer(*g) for g in given])
    assert result == {
        "replayed": len(given),
        "already_recorded": 0,
        "history_only": 0,
        "outdated": 0,
        "actions": 0,
        "skipped": 0,
    }

    # The same answers, given on time in Anki on a copy without the reader.
    desktop.col.close()
    copy = tmp_path / "on-time.anki2"
    copy.write_bytes((tmp_path / "desktop.anki2").read_bytes())
    desktop.col = Collection(str(tmp_path / "desktop.anki2"))
    on_time = Desktop(copy, desktop.url, clock)
    for g in given:
        on_time.answer(*g)
    desktop.sync()
    for card in cards:
        assert desktop.schedule(card) == on_time.schedule(card)
        assert desktop.history(card) == on_time.history(card)
    on_time.col.close()


def test_sending_answers_again_changes_nothing(desktop, make_engine):
    card = review_card(desktop, "r")
    desktop.sync(upload=True)
    answers = [answer(card, 3, time.time() - 3600)]
    make_engine().replay_answers(answers)
    desktop.sync()
    before = desktop.schedule(card), desktop.history(card)
    result = make_engine().replay_answers(answers)
    assert result["already_recorded"] == 1
    assert result["replayed"] == 0
    desktop.sync()
    assert (desktop.schedule(card), desktop.history(card)) == before


def test_a_later_review_in_anki_keeps_the_schedule(desktop, make_engine):
    card = review_card(desktop, "r")
    desktop.sync(upload=True)
    make_engine().build_cards()
    now = time.time()
    desktop.answer(card, 3, now - 3600)
    desktop.sync()
    schedule, history = desktop.schedule(card), desktop.history(card)

    result = make_engine().replay_answers([answer(card, 1, now - 7200)])
    assert result["history_only"] == 1
    desktop.sync()
    assert desktop.schedule(card) == schedule
    assert len(desktop.history(card)) == len(history) + 1
    last_two = [tuple(entry[:2]) for entry in desktop.history(card)][-2:]
    assert last_two == [(int((now - 7200) * 1000), 1), (int((now - 3600) * 1000), 3)]
    # Repeating it adds nothing.
    assert make_engine().replay_answers([answer(card, 1, now - 7200)])["already_recorded"] == 1


def test_suspended_cards_stay_suspended(desktop, make_engine):
    card = review_card(desktop, "r")
    desktop.col.sched.suspend_cards([card])
    desktop.sync(upload=True)
    assert make_engine().replay_answers([answer(card, 3, time.time() - 60)])["history_only"] == 1
    desktop.sync()
    assert desktop.schedule(card)[1] == -1


def test_impossible_answers_are_skipped(desktop, make_engine):
    card = review_card(desktop, "r")
    desktop.sync(upload=True)
    before = desktop.history(card)
    now = time.time()
    answers = [answer(card, 3, 1000), answer(12345, 3, now - 60)]
    result = make_engine().replay_answers(answers)
    assert result == {
        "replayed": 0,
        "already_recorded": 0,
        "history_only": 0,
        "outdated": 0,
        "actions": 0,
        "skipped": 2,
    }
    desktop.sync()
    assert desktop.history(card) == before


def test_a_full_upload_from_another_device_is_downloaded(desktop, make_engine):
    first = review_card(desktop, "r")
    desktop.sync(upload=True)
    make_engine().replay_answers([answer(first, 3, time.time() - 3600)])
    desktop.sync()
    second = review_card(desktop, "s")
    desktop.col.mod_schema(check=False)
    desktop.sync(upload=True)
    assert make_engine().replay_answers([answer(second, 3, time.time() - 60)])["replayed"] == 1
    desktop.sync()
    assert len(desktop.history(first)) == len(desktop.history(second)) == 4


def test_replays_again_if_the_server_changes_midway(desktop, make_engine):
    card = review_card(desktop, "r")
    desktop.sync(upload=True)
    engine = make_engine()
    replay, uploads = engine._replay, []

    def replay_then_upload(col, answers):
        result = replay(col, answers)
        if not uploads:
            uploads.append(1)
            desktop.col.mod_schema(check=False)
            desktop.sync(upload=True)
        return result

    engine._replay = replay_then_upload
    assert engine.replay_answers([answer(card, 3, time.time() - 3600)])["replayed"] == 1
    desktop.sync()
    assert len(desktop.history(card)) == 4


def test_backs_up_before_changing_anything(desktop, make_engine, tmp_path):
    card = review_card(desktop, "r")
    desktop.sync(upload=True)
    make_engine().replay_answers([])
    assert not (tmp_path / "data/backups").exists()
    make_engine().replay_answers([answer(card, 3, time.time() - 60)])
    assert len(list((tmp_path / "data/backups").iterdir())) == 1


def test_never_uploads_to_an_empty_server(make_engine):
    engine = make_engine()
    with engine._open(engine._path) as col:
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "x"
        col.add_note(note, col.decks.id("Default"))
    with pytest.raises(EngineError):
        engine.build_cards()


def day_start(desktop):
    return desktop.col._backend.sched_timing_today().next_day_at - DAY


def set_limits(desktop, new, reviews=200):
    config = desktop.col.decks.config_dict_for_deck_id(desktop.col.decks.id("Memory"))
    config["new"]["perDay"], config["rev"]["perDay"] = new, reviews
    desktop.col.decks.update_config(config)
    return config


def new_on_day_0(make_engine):
    return sum(c["day"] == 0 and c["kind"] == f.KIND_NEW for c in read_cards(make_engine().build_cards())[1])


def test_yesterdays_answers_keep_todays_counts(desktop, make_engine):
    cards = [desktop.add(f"n{i}", days_ago=3) for i in range(8)]
    set_limits(desktop, 2)
    now = max(time.time() - 5, day_start(desktop) + 1)
    desktop.answer(cards[0], 4, now)
    desktop.answer(cards[1], 4, now + 1)
    desktop.sync(upload=True)
    assert new_on_day_0(make_engine) == 0
    make_engine().replay_answers([answer(cards[2], 4, now - DAY)])
    assert new_on_day_0(make_engine) == 0


@pytest.mark.parametrize("suspended", [False, True])
def test_answers_that_do_not_count_today_leave_newer_counts_elsewhere(desktop, make_engine, suspended):
    cards = [desktop.add(f"n{i}", days_ago=3) for i in range(8)]
    set_limits(desktop, 5)
    now = max(time.time() - 60, day_start(desktop) + 1)
    if suspended:
        desktop.col.sched.suspend_cards([cards[7]])
    desktop.answer(cards[0], 4, now)
    desktop.sync(upload=True)
    desktop.answer(cards[1], 4, now + 1)
    desktop.answer(cards[2], 4, now + 2)
    make_engine().replay_answers([answer(cards[7], 4, now + 3 if suspended else now - DAY)])
    desktop.sync()
    assert desktop.col.decks.get(desktop.col.decks.id("Memory::Verses"))["newToday"][1] == 3
    assert desktop.col.sched.deck_due_tree(desktop.col.decks.id("Memory")).new_count == 2


def test_an_interrupted_replay_changes_nothing(desktop, make_engine, tmp_path, monkeypatch):
    cards = [desktop.add(f"n{i}", days_ago=3) for i in range(8)]
    set_limits(desktop, 2)
    now = max(time.time() - 5, day_start(desktop) + 1)
    desktop.answer(cards[0], 4, now)
    desktop.answer(cards[1], 4, now + 1)
    desktop.sync(upload=True)
    late = [answer(cards[2], 4, now - DAY)]
    engine = make_engine()
    replay_each = engine._replay_each

    def replay_then_stop(col, answers, result):
        replay_each(col, answers, result)
        raise KeyboardInterrupt

    monkeypatch.setattr(engine, "_replay_each", replay_then_stop)
    with pytest.raises(KeyboardInterrupt):
        engine.replay_answers(late)
    # As a killed worker would leave it.
    (tmp_path / "data" / "scratch").mkdir()
    (tmp_path / "data" / "scratch" / "collection.anki2-wal").write_bytes(b"old")
    assert make_engine().replay_answers(late)["replayed"] == 1
    assert new_on_day_0(make_engine) == 0
    assert not (tmp_path / "data" / "scratch").exists()


def test_a_change_made_after_the_answer_survives(desktop, make_engine):
    card = desktop.add("n", days_ago=3)
    desktop.sync(upload=True)
    now = max(time.time() - 60, day_start(desktop) + 1)
    verses = desktop.col.decks.id("Memory::Verses")
    with desktop.clock.at(now + 30):
        desktop.col.decks.rename(verses, "Memory::Renamed")
    make_engine().replay_answers([answer(card, 4, now)])
    desktop.sync()
    assert desktop.col.decks.name(verses) == "Memory::Renamed"


def test_answers_keep_their_order_when_the_clock_was_set_back(desktop, make_engine):
    card = desktop.add("n", days_ago=3)
    desktop.sync(upload=True)
    now = time.time()
    answers = [answer(card, 1, now - 60), answer(card, 3, now - 180)]
    assert make_engine().replay_answers(answers)["replayed"] == 2
    assert make_engine().replay_answers(answers)["already_recorded"] == 2
    desktop.sync()
    assert [entry[1] for entry in desktop.history(card)] == [1, 3]


def test_due_dates_are_spread_as_the_buttons_said(desktop, make_engine):
    ids = [desktop.add(f"r{i}", days_ago=99) for i in range(120)]
    today = desktop.col.sched.today
    for i, card in enumerate(ids):
        # Half are due today. The rest is the load that Anki spreads new due dates around.
        desktop.col.db.execute(
            "update cards set type = 2, queue = 2, ivl = 30, factor = 2500, reps = 5, due = ?, data = ? where id = ?",
            today if i < 60 else today + 25 + i % 20, '{"s":30.0,"d":5.0}', card,
        )  # fmt: skip
    config = desktop.col.decks.config_dict_for_deck_id(desktop.col.decks.id("Memory::Verses"))
    config["easyDaysPercentages"] = [1.0] * 6 + [0.0]
    desktop.col.decks.update_config(config)
    desktop.sync(upload=True)

    at = max(time.time() - 60, day_start(desktop) + 1)
    first = read_cards(make_engine(days=1).build_cards())[1][0]
    others = [card for card in ids[:60] if card != first["id"]]
    late = [answer(card, 3, at + i / 10) for i, card in enumerate([first["id"], *others])]
    make_engine().replay_answers(late)
    desktop.sync()
    assert desktop.schedule(first["id"])[3] == first["next"][2]
    noon = day_start(desktop) + DAY / 3
    weekdays = {time.localtime(noon + desktop.schedule(card)[3] * DAY).tm_wday for card in ids[:60]}
    assert len(weekdays) > 1
    assert 6 not in weekdays


def test_buried_cards_come_back_tomorrow(desktop, make_engine):
    cards = [desktop.add(f"n{i}", days_ago=3) for i in range(4)]
    set_limits(desktop, 1)
    desktop.sync(upload=True)
    desktop.col._backend.sched_timing_today()  # does the unburying due today
    desktop.col.sched.bury_cards([cards[0]])
    desktop.sync()
    _, chosen = read_cards(make_engine(days=4).build_cards())
    assert sorted(c["id"] for c in chosen) == cards
    assert next(c for c in chosen if c["id"] == cards[0])["day"] > 0


def test_a_deck_listed_with_its_parent_counts_once(desktop, make_engine):
    for i in range(8):
        desktop.add(f"n{i}", days_ago=3)
    set_limits(desktop, 2)
    desktop.sync(upload=True)
    decks, cards = read_cards(make_engine(decks=("Memory::Verses", "Memory"), days=1).build_cards())
    assert [deck[:2] for deck in decks] == [("Memory", 0xFFFF), ("Verses", 0)]
    assert len(cards) == 2


def test_todays_answers_count_on_other_devices(desktop, make_engine):
    cards = [desktop.add(f"n{i}", days_ago=3) for i in range(8)]
    set_limits(desktop, 5)
    desktop.sync(upload=True)
    make_engine().build_cards()
    start = max(time.time() - 60, day_start(desktop) + 1)
    desktop.answer(cards[0], 4, start + 5)
    desktop.sync()
    make_engine().replay_answers([answer(card, 4, start + i) for i, card in enumerate(cards[1:4])])
    desktop.sync()
    assert desktop.col.decks.get(desktop.col.decks.id("Memory::Verses"))["newToday"][1] == 4
    assert desktop.col.sched.deck_due_tree(desktop.col.decks.id("Memory")).new_count == 1


def add_pair(desktop):
    """The two cards of one note."""
    with desktop.clock.at(time.time() - 3 * DAY):
        note = desktop.col.new_note(desktop.col.models.by_name("Basic (and reversed card)"))
        note["Front"], note["Back"] = "a", "b"
        desktop.col.add_note(note, desktop.col.decks.id("Memory::Verses"))
    return note.card_ids()


@pytest.mark.parametrize(
    ("kind", "queues"),
    [
        (f.RECORD_BURY_CARD, [-3, 0]),
        (f.RECORD_BURY_NOTE, [-3, -3]),
        (f.RECORD_SUSPEND_CARD, [-1, 0]),
        (f.RECORD_SUSPEND_NOTE, [-1, -1]),
    ],
)
def test_burying_and_suspending_reach_anki(desktop, make_engine, kind, queues):
    pair = add_pair(desktop)
    desktop.sync(upload=True)
    given = [answer(pair[0], kind, max(time.time() - 5, day_start(desktop) + 1))]
    for counted in ("actions", "already_recorded"):  # sending them again changes nothing
        assert make_engine().replay_answers(given)[counted] == 1
        desktop.sync()
        assert [desktop.schedule(card)[1] for card in pair] == queues
        assert desktop.history(pair[0]) == []


def test_burying_ends_with_its_day_and_suspending_does_not(desktop, make_engine):
    buried, suspended = add_pair(desktop), add_pair(desktop)
    desktop.sync(upload=True)
    yesterday = time.time() - DAY
    make_engine().replay_answers(
        [answer(buried[0], f.RECORD_BURY_NOTE, yesterday), answer(suspended[0], f.RECORD_SUSPEND_NOTE, yesterday)]
    )
    desktop.sync()
    assert [desktop.schedule(card)[1] for card in buried + suspended] == [0, 0, -1, -1]


def test_a_card_answered_and_then_suspended_keeps_the_answer(desktop, make_engine):
    card = review_card(desktop, "a")
    desktop.sync(upload=True)
    at = time.time() - 30
    result = make_engine().replay_answers([answer(card, 3, at), answer(card, f.RECORD_SUSPEND_CARD, at + 10)])
    assert (result["replayed"], result["actions"]) == (1, 1)
    desktop.sync()
    assert desktop.schedule(card)[1] == -1
    assert len(desktop.history(card)) == 4


def just_now(desktop):
    return max(time.time() - 60, day_start(desktop) + 1)


def test_sending_an_action_again_does_not_undo_a_later_change(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    at = just_now(desktop)
    given = [answer(card, kind, at + i) for i, kind in enumerate([f.RECORD_SUSPEND_CARD, f.RECORD_UNFLAG_CARD])]
    make_engine().replay_answers(given)
    desktop.sync()
    desktop.col.sched.unsuspend_cards([card])
    desktop.col.set_user_flag_for_cards(3, [card])
    desktop.sync()
    assert make_engine().replay_answers(given)["already_recorded"] == 2
    desktop.sync()
    assert desktop.schedule(card)[1] == 0
    assert desktop.col.get_card(card).user_flag() == 3


def test_a_change_in_anki_only_stops_burying(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    at = just_now(desktop)
    desktop.answer(card, 1, at + 20)
    note = desktop.col.get_card(card).note()
    note["Back"] = "changed"
    desktop.col.update_note(note)
    desktop.sync()

    def send(*kinds):
        result = make_engine().replay_answers([answer(card, kind, at + i) for i, kind in enumerate(kinds)])
        desktop.sync()
        return result["outdated"], result["actions"], desktop.schedule(card)[1]

    assert send(f.RECORD_BURY_CARD) == (1, 0, 1)
    assert send(f.RECORD_SUSPEND_NOTE, f.RECORD_MARK_NOTE) == (0, 2, -1)
    note = desktop.col.get_card(card).note()
    assert note.has_tag("marked")
    assert note["Back"] == "changed"


def test_late_records_leave_the_dates_of_other_cards_alone(desktop, make_engine):
    config = set_limits(desktop, 20)
    config["new"]["bury"] = True
    desktop.col.decks.update_config(config)
    first, second = add_pair(desktop)
    other = desktop.add("n", days_ago=3)
    desktop.sync(upload=True)
    before = {c: desktop.col.get_card(c).mod for c in (second, other)}
    yesterday = time.time() - DAY
    make_engine().replay_answers([answer(first, 4, yesterday), answer(other, f.RECORD_BURY_NOTE, yesterday)])
    desktop.sync()
    assert {c: desktop.col.get_card(c).mod for c in (second, other)} == before


def test_a_buried_learning_card_comes_back_with_its_day(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    at = just_now(desktop)
    make_engine().replay_answers([answer(card, 3, at), answer(card, f.RECORD_BURY_CARD, at + 5)])
    _, cards = read_cards(make_engine(days=2).build_cards())
    assert [(c["id"], c["day"], c["due_at"]) for c in cards] == [(card, 1, 0)]


def test_burying_survives_newer_settings_on_the_server(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    make_engine().build_cards()
    at = just_now(desktop)
    # As a device does that has been open since yesterday.
    desktop.col.set_config("lastUnburied", desktop.col._backend.sched_timing_today().days_elapsed - 1)
    desktop.sync()
    make_engine().replay_answers([answer(card, f.RECORD_BURY_CARD, at)])
    _, cards = read_cards(make_engine(days=2).build_cards())
    assert [c["day"] for c in cards] == [1]


def test_actions_on_siblings_keep_their_order_when_the_clock_was_set_back(desktop, make_engine):
    first, second = add_pair(desktop)
    desktop.sync(upload=True)
    at = just_now(desktop)
    make_engine().replay_answers([answer(first, f.RECORD_MARK_NOTE, at + 30), answer(second, f.RECORD_UNMARK_NOTE, at)])
    desktop.sync()
    assert not desktop.col.get_card(first).note().has_tag("marked")


def test_custom_study_raises_the_first_days_limit(desktop, make_engine):
    for i in range(10):
        desktop.add(f"n{i}", days_ago=3)
    set_limits(desktop, 2)
    verses = desktop.col.decks.id("Memory::Verses")
    desktop.col._backend.extend_limits(deck_id=verses, new_delta=5, review_delta=3)
    desktop.sync(upload=True)
    decks, cards = read_cards(make_engine(decks=("Memory::Verses",)).build_cards())
    assert sum(c["day"] == 0 for c in cards) == 7
    # The more new cards may take, the more reviews there may be in all.
    assert [deck[2:] for deck in decks] == [(2, 200, 7, 208)]


def test_flags_and_marks_go_both_ways(desktop, make_engine):
    first, second = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.sync(upload=True)
    at = time.time() - 60

    def after(*kinds):
        make_engine().replay_answers([answer(first, kind, at + i) for i, kind in enumerate(kinds)])
        _, cards = read_cards(make_engine(days=1).build_cards())
        desktop.sync()
        card = desktop.col.get_card(first)
        flags = {c["id"]: c["flags"] for c in cards}
        assert flags[second] == 0
        return card.user_flag(), card.note().has_tag("marked"), flags[first]

    assert after(f.RECORD_FLAG_CARD, f.RECORD_MARK_NOTE) == (1, True, f.FLAG_FLAGGED | f.FLAG_MARKED)
    at += 10
    assert after(f.RECORD_UNFLAG_CARD, f.RECORD_UNMARK_NOTE) == (0, False, 0)


@pytest.mark.parametrize("flag_first", [True, False])
def test_a_late_flag_survives_the_answer_to_a_sibling(desktop, make_engine, flag_first):
    pair = add_pair(desktop)
    bury_siblings(desktop)
    desktop.sync(upload=True)
    yesterday = time.time() - DAY
    records = [answer(pair[1], f.RECORD_FLAG_CARD, yesterday), answer(pair[0], 3, yesterday + 10)]
    if not flag_first:
        records = [answer(pair[0], 3, yesterday), answer(pair[1], f.RECORD_FLAG_CARD, yesterday + 10)]
    assert make_engine().replay_answers(records)["actions"] == 1
    desktop.sync()
    assert desktop.col.get_card(pair[1]).user_flag() == 1
    assert desktop.schedule(pair[1])[1] == 0


def test_a_suspended_card_that_anki_buried_since_is_suspended(desktop, make_engine):
    pair = add_pair(desktop)
    bury_siblings(desktop)
    desktop.sync(upload=True)
    at = just_now(desktop)
    desktop.answer(pair[0], 3, at + 2)
    assert desktop.schedule(pair[1])[1] == -2
    desktop.sync()
    assert make_engine().replay_answers([answer(pair[1], f.RECORD_SUSPEND_CARD, at)])["actions"] == 1
    desktop.sync()
    assert desktop.schedule(pair[1])[1] == -1


def test_a_card_buried_yesterday_after_it_was_suspended(desktop, make_engine):
    pair = add_pair(desktop)
    bury_siblings(desktop)
    desktop.sync(upload=True)
    yesterday = time.time() - DAY
    desktop.answer(pair[0], 3, yesterday + 10)
    # As Anki does when the next day starts; the card keeps the date.
    desktop.col.db.execute("update cards set queue = 0, usn = -1 where id = ?", pair[1])
    desktop.sync()
    assert make_engine().replay_answers([answer(pair[1], f.RECORD_SUSPEND_CARD, yesterday)])["actions"] == 1
    desktop.sync()
    assert desktop.schedule(pair[1])[1] == -1


def test_a_late_flag_does_not_undo_a_review_elsewhere(desktop, make_engine):
    pair = add_pair(desktop)
    bury_siblings(desktop)
    desktop.sync(upload=True)
    yesterday = time.time() - DAY
    desktop.answer(pair[1], 4, yesterday - 60)  # not synced yet
    make_engine().replay_answers([answer(pair[0], 3, yesterday), answer(pair[1], f.RECORD_FLAG_CARD, yesterday + 10)])
    before = desktop.schedule(pair[1])
    desktop.sync()
    assert desktop.schedule(pair[1])[2:7] == before[2:7]


def test_records_from_a_fast_clock_keep_their_order(desktop, make_engine, clock):
    flagged, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.sync(upload=True)
    now = time.time()
    given = [
        answer(flagged, f.RECORD_FLAG_CARD, now + 200),
        answer(flagged, f.RECORD_UNFLAG_CARD, now),
        answer(card, 1, now + 200),
        answer(card, 3, now),
        answer(card, 4, now - 60),
    ]
    result = make_engine().replay_answers(given)
    assert (result["actions"], result["replayed"]) == (2, 3)
    with clock.at(now + 250):
        assert make_engine().replay_answers(given)["already_recorded"] == 5
    desktop.sync()
    assert desktop.col.get_card(flagged).user_flag() == 0
    assert [entry[1] for entry in desktop.history(card)] == [1, 3, 4]
    assert desktop.history(card)[0][0] <= time.time() * 1000


def test_a_lost_reply_from_the_server_does_not_repeat_an_action(desktop, make_engine, monkeypatch):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    given = [answer(card, f.RECORD_SUSPEND_CARD, just_now(desktop))]
    engine = make_engine()
    sync, calls = engine._sync, []

    def lose_the_second_reply(col):
        calls.append(required := sync(col))
        if len(calls) == 2:
            raise ConnectionError
        return required

    monkeypatch.setattr(engine, "_sync", lose_the_second_reply)
    with pytest.raises(ConnectionError):
        engine.replay_answers(given)
    desktop.sync()
    assert desktop.schedule(card)[1] == -1
    desktop.col.sched.unsuspend_cards([card])
    desktop.sync()
    assert make_engine().replay_answers(given)["already_recorded"] == 1
    desktop.sync()
    assert desktop.schedule(card)[1] == 0


@pytest.mark.parametrize("kind", [3, f.RECORD_MARK_NOTE, f.RECORD_SUSPEND_CARD])
def test_a_late_record_leaves_newer_dates(desktop, make_engine, kind):
    card = desktop.add("a", days_ago=3)
    desktop.col.set_deck([card], desktop.col.decks.id("Memory::Other"))
    note = desktop.col.get_card(card).note()
    note["Back"] = "changed"
    desktop.col.update_note(note)
    dates = desktop.col.get_card(card).mod, desktop.col.get_note(note.id).mod
    desktop.sync(upload=True)
    make_engine().replay_answers([answer(card, kind, time.time() - 300)])
    desktop.sync()
    assert desktop.col.get_card(card).mod >= dates[0]
    assert desktop.col.get_note(note.id).mod >= dates[1]


def test_a_deck_with_missing_options_uses_the_defaults(desktop, make_engine):
    desktop.add("a", days_ago=3)
    deck = desktop.col.decks.get(desktop.col.decks.id("Memory::Verses"))
    deck["conf"] = 12345
    desktop.col.decks.update_dict(deck)
    desktop.sync(upload=True)
    assert len(read_cards(make_engine().build_cards())[1]) == 1


def test_the_defaults_for_missing_options_also_hold_after_a_miss(desktop, make_engine):
    config = set_limits(desktop, 20)
    config["new"]["delays"] = [1440.0]  # Anki's own defaults have 1 and 10 minutes
    desktop.col.decks.update_config(config)
    card = desktop.add("a", days_ago=3)
    deck = desktop.col.decks.get(desktop.col.decks.id("Memory::Verses"))
    deck["conf"] = 12345
    desktop.col.decks.update_dict(deck)
    desktop.sync(upload=True)
    assert all(good > 0 and easy > 0 for good, easy in read_repeats(make_engine().build_cards())[card])


def test_a_fast_clock_with_answers_to_several_cards(desktop, make_engine):
    x, y, z = (desktop.add(front, days_ago=3) for front in "xyz")
    desktop.sync(upload=True)
    now = time.time()
    given = [answer(y, 3, now + 200), answer(z, 3, now + 201), answer(x, 1, now + 202), answer(x, 3, now + 203)]
    given.append(answer(x, f.RECORD_BURY_CARD, now + 204))
    result = make_engine().replay_answers(given)
    assert (result["replayed"], result["actions"], result["history_only"]) == (4, 1, 0)
    desktop.sync()
    assert [entry[1] for entry in desktop.history(x)] == [1, 3]
    assert desktop.schedule(x)[1] == -3


def test_an_answer_from_over_a_week_ago_leaves_buried_cards(desktop, make_engine):
    buried, card, other = (desktop.add(front, days_ago=20) for front in "bco")
    desktop.col.db.execute("update col set crt = crt - ?", 100 * DAY)
    desktop.col.close()
    desktop.col.reopen()
    desktop.col._backend.sched_timing_today()  # Anki notices the day before the burying
    assert desktop.col.get_config("lastUnburied") >= 100
    desktop.col.sched.bury_cards([buried])
    before = desktop.schedule(buried)
    desktop.sync(upload=True)
    result = make_engine().replay_answers(
        [answer(card, 3, time.time() - 9 * DAY), answer(other, f.RECORD_BURY_CARD, just_now(desktop))]
    )
    assert (result["replayed"], result["actions"]) == (1, 1)
    make_engine().build_cards()
    desktop.sync()
    desktop.col.sched.get_queued_cards()
    assert desktop.schedule(buried) == before
    assert desktop.schedule(other)[1] == -3


def test_a_stop_right_after_the_replay_does_not_repeat_anything(desktop, make_engine, monkeypatch):
    card, suspended = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.sync(upload=True)
    now = time.time()
    given = [answer(card, 3, now + 200), answer(suspended, f.RECORD_SUSPEND_CARD, now)]
    engine = make_engine()
    move = os.replace

    def stop_after_the_move(new, path):
        move(new, path)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", stop_after_the_move)
        with pytest.raises(KeyboardInterrupt):
            engine.replay_answers(given)
    assert make_engine().replay_answers(given)["already_recorded"] == 2
    desktop.sync()
    assert len(desktop.history(card)) == 1


@pytest.mark.parametrize("suspended", [True, False])
def test_a_card_without_a_deck_does_not_block_the_others(desktop, make_engine, suspended):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    if suspended:
        desktop.col.sched.suspend_cards([lost])
    desktop.col.db.execute("update cards set did = 12345, usn = -1 where id = ?", lost)
    desktop.sync(upload=True)
    now = time.time()
    result = make_engine().replay_answers([answer(lost, 3, now - 60), answer(card, 3, now - 30)])
    assert sum(result.values()) == 2 and result["replayed"] >= 1
    desktop.sync()
    assert len(desktop.history(card)) == 1
    if suspended:
        assert len(desktop.history(lost)) == 1


def test_a_broken_deck_does_not_lose_answers_in_others(desktop, make_engine, monkeypatch):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    queue = type(desktop.col.sched).get_queued_cards

    def fail(*args, **kwargs):
        raise InvalidInput("made up", None, None, None)

    monkeypatch.setattr(type(desktop.col.sched), "get_queued_cards", fail)
    assert make_engine().replay_answers([answer(card, 3, time.time() - 60)])["replayed"] == 1
    monkeypatch.setattr(type(desktop.col.sched), "get_queued_cards", queue)
    desktop.sync()
    assert len(desktop.history(card)) == 1


def test_an_answer_that_failed_can_be_sent_again(desktop, make_engine, monkeypatch):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    given = [answer(card, 3, time.time() - 60)]

    def fail(*args):
        raise InvalidInput("made up", None, None, None)

    with monkeypatch.context() as patch:
        patch.setattr(Engine, "_answer", fail)
        assert make_engine().replay_answers(given)["skipped"] == 1
    assert make_engine().replay_answers(given)["replayed"] == 1


def test_a_deck_without_its_parent(desktop, make_engine):
    card = desktop.add("a", deck="Memory::Gone::Child", days_ago=3)
    desktop.col.db.execute("delete from decks where id = ?", desktop.col.decks.id("Memory::Gone"))
    desktop.sync(upload=True)
    assert make_engine().replay_answers([answer(card, 3, just_now(desktop))])["replayed"] == 1


def test_a_card_without_a_note_is_left_out(desktop, make_engine):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.col.db.execute("delete from notes where id = (select nid from cards where id = ?)", lost)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


@pytest.mark.parametrize("column", ["ivl = -5", "lapses = -1"])
def test_a_damaged_card_does_not_stop_answers_to_others(desktop, make_engine, column):
    damaged, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.col.decks.set_current(desktop.col.decks.id("Memory::Verses"))
    desktop.col.db.execute(f"update cards set {column} where id = ?", damaged)
    desktop.sync(upload=True)
    now = time.time()
    given = [answer(damaged, 3, now - 60), answer(card, 3, now - 30)]
    result = make_engine().replay_answers(given)
    assert (result["skipped"], result["replayed"]) == (1, 1)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


def test_a_database_error_with_a_good_card_keeps_the_answers(desktop, make_engine, monkeypatch):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)

    def fail(*args):
        raise DBError("made up", None, None, None)

    monkeypatch.setattr(Engine, "_answer", fail)
    given = [answer(card, 3, time.time() - 60)]
    with pytest.raises(DBError):
        make_engine().replay_answers(given)


@pytest.mark.parametrize(
    "change",
    [
        "update cards set ord = 7 where id = ?",
        "update notes set mid = 5 where id = (select nid from cards where id = ?)",
    ],
)
def test_a_card_without_a_template_is_left_out(desktop, make_engine, change):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.col.db.execute(change, lost)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


def test_cards_that_need_pictures_are_left_out(desktop, make_engine):
    desktop.add("<img src=a.png>")
    desktop.add("q", back="<img src=a.png>")
    desktop.add("area", back="[latex]$r^2$[/latex] (circle)")
    card = desktop.add("good", back="USD [$]")
    desktop.sync(upload=True)
    assert {c["id"] for c in read_cards(make_engine().build_cards())[1]} == {card}


def test_other_cards_take_the_place_of_the_left_out_ones(desktop, make_engine):
    set_limits(desktop, 2)
    for i in range(6):
        desktop.add(f"<img src={i}.png>")
    good = [desktop.add(front) for front in "abc"]
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    assert [(c["id"], c["day"]) for c in cards] == [(good[0], 0), (good[1], 0), (good[2], 1)]


def test_latex_that_is_not_shown_does_not_matter(desktop, make_engine):
    model = desktop.col.models.by_name("Basic")
    desktop.col.models.add_field(model, desktop.col.models.new_field("Source"))
    desktop.col.models.update_dict(model)
    card = desktop.add("a")
    note = desktop.col.get_card(card).note()
    note["Source"] = "[latex]x[/latex]"
    desktop.col.update_note(note)
    desktop.sync(upload=True)
    assert len(read_cards(make_engine().build_cards())[1]) == 1


@pytest.mark.parametrize("kind", [3, f.RECORD_BURY_NOTE, f.RECORD_SUSPEND_NOTE])
def test_a_damaged_sibling_does_not_matter(desktop, make_engine, kind):
    bury_siblings(desktop)
    (first, second), card = add_pair(desktop), desktop.add("b", days_ago=3)
    desktop.col.db.execute("update cards set ivl = -5 where id = ?", second)
    desktop.sync(upload=True)
    before = desktop.schedule(second), desktop.schedule(first)
    at = just_now(desktop)
    result = make_engine().replay_answers([answer(first, kind, at), answer(card, 3, at)])
    assert (result["skipped"], result["replayed"] + result["actions"]) == (0, 2)
    desktop.sync()
    assert desktop.schedule(first) != before[1]
    assert desktop.schedule(second) == before[0]
    assert desktop.col.db.scalar("select count() from cards where nid < 0") == 0


@pytest.mark.parametrize(("kind", "queue"), [(f.RECORD_BURY_NOTE, -3), (f.RECORD_SUSPEND_NOTE, -1)])
def test_a_damaged_note_can_be_buried_and_suspended(desktop, make_engine, kind, queue):
    pair = add_pair(desktop)
    desktop.col.db.execute("update notes set mod = 'x'")
    desktop.sync(upload=True)
    assert make_engine().replay_answers([answer(pair[0], kind, just_now(desktop))])["actions"] == 1
    desktop.sync()
    assert [desktop.schedule(card)[1] for card in pair] == [queue, queue]


def test_a_note_with_too_few_fields_is_left_out(desktop, make_engine):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.col.db.execute("update notes set flds = 'a' where id = (select nid from cards where id = ?)", lost)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


def test_a_card_whose_home_deck_is_gone_is_left_out(desktop, make_engine):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    filtered = desktop.col.decks.new_filtered("Cram")
    desktop.col.db.execute("update cards set did = ?, odid = 12345 where id = ?", filtered, lost)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


def test_a_damaged_note_is_left_out(desktop, make_engine):
    lost, card = desktop.add("a", days_ago=3), desktop.add("b", days_ago=3)
    desktop.col.db.execute("update notes set mod = 'x' where id = (select nid from cards where id = ?)", lost)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]
    given = [answer(lost, f.RECORD_MARK_NOTE, just_now(desktop)), answer(card, 3, just_now(desktop))]
    result = make_engine().replay_answers(given)
    assert (result["skipped"], result["replayed"]) == (1, 1)


def test_a_record_that_is_twice_in_a_log_counts_once(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    now = time.time()
    given = [answer(card, 1, now - 60), answer(card, 3, now - 30), answer(card, 1, now - 60)]
    result = make_engine().replay_answers(given)
    assert (result["replayed"], result["already_recorded"]) == (2, 1)


def test_a_filtered_deck_cannot_be_sent(desktop, make_engine):
    desktop.add("a")
    desktop.col.decks.new_filtered("Cram")
    desktop.sync(upload=True)
    with pytest.raises(EngineError, match="filtered"):
        make_engine(decks=("Cram",)).build_cards()


def test_only_decks_with_cards_count_for_the_limit(desktop, make_engine):
    for i in range(70):
        desktop.col.decks.id(f"Memory::{i:02}::Empty")
    card = desktop.add("a", deck="Memory::50::Used")
    desktop.sync(upload=True)
    decks, cards = read_cards(make_engine().build_cards())
    assert [(name, parent) for name, parent, *_ in decks] == [("Memory", 0xFFFF), ("50", 0), ("Used", 1)]
    assert [(c["id"], c["deck"]) for c in cards] == [(card, 2)]


def test_a_deck_without_cards_keeps_its_number(desktop, make_engine):
    desktop.col.decks.id("Memory::Empty")
    desktop.add("a")
    desktop.sync(upload=True)
    assert [deck[0] for deck in read_cards(make_engine().build_cards())[0]] == ["Memory", "Empty", "Verses"]


def test_actions_are_done_again_on_a_replaced_collection(desktop, make_engine):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    given = [answer(card, f.RECORD_SUSPEND_CARD, time.time() + 2)]
    make_engine().replay_answers(given)
    # The desktop never saw it, and its own collection takes the place of the other.
    desktop.col.models.add_field(model := desktop.col.models.by_name("Basic"), desktop.col.models.new_field("Extra"))
    desktop.col.models.update_dict(model)
    desktop.sync(upload=True)
    assert make_engine().replay_answers(given)["actions"] == 1
    desktop.sync()
    assert desktop.schedule(card)[1] == -1


def test_actions_are_done_again_for_another_sync_account(desktop, make_engine, tmp_path):
    card = desktop.add("a", days_ago=3)
    desktop.sync(upload=True)
    given = [answer(card, f.RECORD_SUSPEND_CARD, just_now(desktop))]
    make_engine().replay_answers(given)
    (tmp_path / "data/sync-account").write_text("another")
    assert make_engine().replay_answers(given)["actions"] == 1


def bury_siblings(desktop):
    config = set_limits(desktop, 20)
    config["new"]["bury"] = config["rev"]["bury"] = True
    desktop.col.decks.update_config(config)


def test_cards_of_one_note_share_a_number(desktop, make_engine):
    config = set_limits(desktop, 20)
    config["new"]["bury"] = False
    desktop.col.decks.update_config(config)
    pair, other = add_pair(desktop), desktop.add("n", days_ago=3)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine(days=1).build_cards())
    notes = {card["id"]: card["note"] for card in cards}
    assert notes[pair[0]] == notes[pair[1]] != notes[other]


def test_yesterdays_answers_do_not_bury_siblings_today(desktop, make_engine):
    config = set_limits(desktop, 20)
    config["new"]["bury"] = True
    desktop.col.decks.update_config(config)
    first, second = add_pair(desktop)
    desktop.sync(upload=True)
    make_engine().replay_answers([answer(first, 4, time.time() - DAY)])
    desktop.sync()
    assert desktop.schedule(second)[1] == 0


def test_only_a_later_review_or_manual_change_keeps_the_schedule(desktop, make_engine):
    moved, rescheduled = review_card(desktop, "m"), review_card(desktop, "r")
    now_ms = int(time.time() * 1000)
    for card, kind in ((moved, 4), (rescheduled, 5)):
        desktop.col.db.execute("insert into revlog values (?, ?, -1, 0, 5, 5, 2500, 0, ?)", now_ms - kind, card, kind)
    desktop.sync(upload=True)
    at = time.time() - 3600
    result = make_engine().replay_answers([answer(moved, 3, at), answer(rescheduled, 3, at + 1)])
    assert (result["history_only"], result["replayed"]) == (1, 1)


def test_cramming_in_anki_does_not_keep_the_schedule(desktop, make_engine):
    card = review_card(desktop, "r")
    filtered = desktop.col.decks.new_filtered("Memory::Cram")
    deck = desktop.col.decks.get(filtered)
    deck["terms"], deck["resched"] = [["", 100, 0]], False
    desktop.col.decks.save(deck)
    desktop.col.sched.rebuild_filtered_deck(filtered)
    now = time.time()
    desktop.answer(card, 3, now - 10)
    assert desktop.history(card)[-1][5] == 3
    desktop.sync(upload=True)
    result = make_engine().replay_answers([answer(card, 3, now - 60)])
    assert (result["history_only"], result["replayed"]) == (0, 1)


def test_cards_in_filtered_decks_are_answered_in_their_own_deck(desktop, make_engine):
    card = review_card(desktop, "r")
    before = desktop.schedule(card)
    filtered = desktop.col.decks.new_filtered("Memory::Cram")
    deck = desktop.col.decks.get(filtered)
    deck["terms"], deck["resched"] = [["", 100, 0]], False
    desktop.col.decks.save(deck)
    desktop.col.sched.rebuild_filtered_deck(filtered)
    assert desktop.col.get_card(card).did == filtered
    desktop.sync(upload=True)

    decks, cards = read_cards(make_engine(days=1).build_cards())
    assert [deck[0] for deck in decks] == ["Memory", "Verses"]
    assert all(c["deck"] == 1 for c in cards)
    assert make_engine().replay_answers([answer(card, 3, time.time() - 60)])["replayed"] == 1
    desktop.sync()
    assert desktop.col.get_card(card).did == desktop.col.decks.id("Memory::Verses")
    assert desktop.schedule(card)[3] > before[3]
    assert desktop.schedule(card)[5] == before[5] + 1


def test_two_answers_in_the_same_millisecond(desktop, make_engine):
    first, second, third = (review_card(desktop, front) for front in "abc")
    desktop.sync(upload=True)
    at = time.time() - 60
    desktop.answer(third, 3, at + 10)
    desktop.sync()
    answers = [answer(card, 3, at) for card in (first, second, third)]
    result = make_engine().replay_answers(answers)
    assert (result["replayed"], result["history_only"]) == (2, 1)
    assert make_engine().replay_answers(answers)["already_recorded"] == 3


def test_another_sync_account_starts_afresh(desktop, make_engine, tmp_path):
    desktop.add("n")
    desktop.sync(upload=True)
    make_engine().build_cards()
    engine = make_engine()
    (tmp_path / "data/sync-account").write_text("http://trial/\nreader\n")
    engine._path.write_bytes(b"the trial collection")
    assert len(read_cards(engine.build_cards())[1]) == 1


# Cards


def test_one_overlong_card_does_not_stop_the_rest(desktop, make_engine):
    good = desktop.add("good")
    desktop.add("long", "word " * 4000)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [good]


def reader_counts(decks, cards, root):
    """New cards and reviews of today in a deck, counted as StudyQueue::survey() in crosspoint-reader does."""
    used = [[0, 0] for _ in decks]
    counts = [0, 0]
    for fresh in (False, True):
        for card in cards:
            above = [card["deck"]]
            while above[-1] != root and decks[above[-1]][1] != 0xFFFF:
                above.append(decks[above[-1]][1])
            if card["day"] > 0 or card["due_at"] or (card["kind"] == f.KIND_NEW) != fresh or above[-1] != root:
                continue
            if any((fresh and used[d][0] >= decks[d][4]) or sum(used[d]) >= decks[d][5] for d in above):
                continue
            for deck in above:
                used[deck][0 if fresh else 1] += 1
            counts[0 if fresh else 1] += 1
    return tuple(counts)


def assert_counts_match(desktop, make_engine):
    decks, cards = read_cards(make_engine().build_cards())
    desktop.sync()
    expected = {}

    def walk(node):
        expected[node.name] = (node.new_count, node.review_count)
        for child in node.children:
            walk(child)

    walk(desktop.col.sched.deck_due_tree())
    assert {deck[0]: reader_counts(decks, cards, i) for i, deck in enumerate(decks)} == {
        deck[0]: expected[deck[0]] for deck in decks
    }
    return expected


def test_every_deck_has_as_many_cards_as_in_anki(desktop, make_engine, clock):
    set_limits(desktop, 2, reviews=5)
    names = ["Memory::Catechism", "Memory::Verses", "Memory::Verses::Psalms"]
    reviews = {name: [desktop.add(f"r{name}{i}", deck=name, days_ago=9) for i in range(6)] for name in names}
    with clock.at(time.time() - DAY):
        desktop.col.sched.set_due_date([card for cards in reviews.values() for card in cards], "0")
    for name in names:
        for i in range(3):
            desktop.add(f"n{name}{i}", deck=name)
    desktop.sync(upload=True)
    counts = assert_counts_match(desktop, make_engine)
    assert counts["Memory"] == counts["Verses"] == counts["Psalms"] == (0, 5)

    # What was studied today is off the limits of a deck and the ones above it.
    at = just_now(desktop)
    make_engine().replay_answers([answer(card, 3, at + i / 100) for i, card in enumerate(reviews[names[2]][:2])])
    desktop.sync()
    counts = assert_counts_match(desktop, make_engine)
    assert (counts["Memory"][1], counts["Catechism"][1], counts["Psalms"][1]) == (3, 5, 3)


def test_a_subdeck_brings_no_sibling_of_a_card_for_the_same_day(desktop, make_engine):
    col = desktop.col
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"], note["Back"] = "text", "reference"
    col.add_note(note, col.decks.id("Memory::A"))
    first, second = note.card_ids()
    col.set_deck([second], col.decks.id("Memory::B"))
    for bury in (True, False):
        config = col.decks.config_dict_for_deck_id(col.decks.id("Memory"))
        config["new"]["bury"] = bury
        col.decks.update_config(config)
        desktop.sync(upload=True)
        _, cards = read_cards(make_engine().build_cards())
        assert {c["id"]: c["day"] for c in cards} == {first: 0, second: 1 if bury else 0}


def test_limits_from_the_top_hold_for_subdecks_too(desktop, make_engine):
    set_limits(desktop, 2)
    desktop.col.set_config("applyAllParentLimits", True)
    for name in ("Memory::A", "Memory::B"):
        for i in range(4):
            desktop.add(f"{name}{i}", deck=name)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    assert sum(c["day"] == 0 for c in cards) == 2


def test_cards_over_the_limit_are_left_out_untried(desktop, make_engine, monkeypatch):
    monkeypatch.setattr("anki_crosspoint_api.engine.MAX_CARDS", 5)
    tried = []
    repeats = Engine._repeats
    monkeypatch.setattr(Engine, "_repeats", lambda *args: tried.append(1) or repeats(*args))
    set_limits(desktop, 3)
    for i in range(9):
        desktop.add(str(i), days_ago=3)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    assert [c["day"] for c in cards] == [0, 0, 0, 1, 1]
    assert len(tried) == 5


def test_a_card_left_out_still_counts_for_the_subdecks(desktop, make_engine, monkeypatch):
    config = set_limits(desktop, 3)
    config["new"]["bury"] = True
    desktop.col.decks.update_config(config)
    for name in "012":
        desktop.add(name, deck="Memory::A")
    first, second = add_pair(desktop)
    desktop.col.set_deck([first], desktop.col.decks.id("Memory::A"))
    desktop.col.set_deck([second], desktop.col.decks.id("Memory::B"))
    other = desktop.add("y", deck="Memory::B")
    limited = desktop.col.decks.get_config(desktop.col.decks.add_config_returning_id("one", config))
    limited["new"]["perDay"] = 1
    desktop.col.decks.update_config(limited)
    deck = desktop.col.decks.by_name("Memory::B")
    deck["conf"] = limited["id"]
    desktop.col.decks.save(deck)
    desktop.sync(upload=True)
    days = {}
    for room in (4096, 5):
        monkeypatch.setattr("anki_crosspoint_api.engine.MAX_CARDS", room)
        days[room] = {c["id"]: c["day"] for c in read_cards(make_engine().build_cards())[1]}
    assert second not in days[5]
    assert days[5] == {card: days[4096][card] for card in days[5]}
    assert days[5][other] == 0


def test_a_new_card_left_out_buries_no_review(desktop, make_engine, monkeypatch):
    config = set_limits(desktop, 2)
    config["new"]["bury"] = config["rev"]["bury"] = True
    desktop.col.decks.update_config(config)
    for i in range(8):
        desktop.add(str(i), deck="Memory::0")
    new, review = add_pair(desktop)
    desktop.col.set_deck([new], desktop.col.decks.id("Memory::A"))
    desktop.col.set_deck([review], desktop.col.decks.id("Memory::B"))
    desktop.col.sched.set_due_date([review], "5")
    desktop.sync(upload=True)
    buries = []
    find = engine_module._siblings_it_buries
    monkeypatch.setattr(
        engine_module, "_siblings_it_buries", lambda *args: buries.append((args[1], find(*args))) or set()
    )
    monkeypatch.setattr(engine_module, "MAX_CARDS", 3)
    cards = read_cards(make_engine().build_cards())[1]
    assert new not in {c["id"] for c in cards}
    assert [found for card, found in buries if card == new and review in found] == []
    assert new in {card for card, _ in buries}


def test_cards_for_subdecks_come_after_the_whole_week(desktop, make_engine, monkeypatch):
    monkeypatch.setattr("anki_crosspoint_api.engine.MAX_CARDS", 20)
    set_limits(desktop, 2)
    for name in ("Memory::A", "Memory::B", "Memory::C"):
        for i in range(9):
            desktop.add(f"{name}{i}", deck=name)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    desktop.col.set_config("applyAllParentLimits", True)
    desktop.sync()
    _, only_parents = read_cards(make_engine().build_cards())
    assert [c["day"] for c in only_parents] == [day for day in range(7) for _ in range(2)]
    assert [c["id"] for c in cards[:14]] == [c["id"] for c in only_parents]
    assert [c["day"] for c in cards[14:]] == [0, 0, 1, 1, 2, 2]


def test_a_subdeck_can_show_a_card_before_its_parent_does(desktop, make_engine):
    set_limits(desktop, 5)
    config = desktop.col.decks.get_config(desktop.col.decks.add_config_returning_id("top"))
    config["new"]["perDay"] = 1
    desktop.col.decks.update_config(config)
    top = desktop.col.decks.by_name("Memory")
    top["conf"] = config["id"]
    desktop.col.decks.save(top)
    ids = [desktop.add(f"a{i}", deck="Memory::A") for i in range(8)]
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    # In the order of the parent deck, which shows one a day.
    assert [(c["id"], c["day"]) for c in cards] == list(zip(ids, [0] * 5 + [1] * 3, strict=True))


def test_other_cards_take_the_place_of_buried_siblings(desktop, make_engine):
    set_limits(desktop, 2)
    col = desktop.col
    config = col.decks.config_dict_for_deck_id(col.decks.id("Memory"))
    config["new"]["bury"] = True
    col.decks.update_config(config)
    for i in range(5):
        note = col.new_note(col.models.by_name("Basic (and reversed card)"))
        note["Front"], note["Back"] = f"text {i}", f"reference {i}"
        col.add_note(note, col.decks.id("Memory::A"))
        col.set_deck([note.card_ids()[1]], col.decks.id("Memory::B"))
    desktop.sync(upload=True)
    decks, cards = read_cards(make_engine().build_cards())
    counts = {deck[0]: reader_counts(decks, cards, i) for i, deck in enumerate(decks)}
    assert counts == {"Memory": (2, 0), "A": (2, 0), "B": (2, 0), "Verses": (0, 0)}
    today = [c["note"] for c in cards if c["day"] == 0]
    assert len(today) == len(set(today)) == 4


@pytest.mark.parametrize("learning", [False, True])
def test_which_siblings_are_buried(desktop, make_engine, clock, learning):
    """A new card does not bury a due review, but a card in its learning steps does."""
    col = desktop.col
    config = col.decks.config_dict_for_deck_id(col.decks.id("Memory"))
    config["new"]["bury"] = config["rev"]["bury"] = True
    col.decks.update_config(config)
    if not learning:
        set_limits(desktop, 5, reviews=0)
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"], note["Back"] = "text", "reference"
    col.add_note(note, col.decks.id("Memory::A"))
    first, second = note.card_ids()
    col.set_deck([second], col.decks.id("Memory::B"))
    with clock.at(time.time() - DAY):
        col.sched.set_due_date([second], "0")
    if learning:
        col.db.execute(
            "update cards set type = 1, queue = 1, due = ?, left = 1001 where id = ?", int(time.time()), first
        )
    assert col.db.scalar("select queue from cards where id = ?", second) == 2
    if not learning:
        for name in ("Memory::A", "Memory::B"):
            deck = col.decks.by_name(name)
            deck["reviewLimit"] = 5
            col.decks.save(deck)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    days = {c["id"]: c["day"] for c in cards}
    assert days[first] == 0
    assert days[second] == (1 if learning else 0)


def turn_on_burying(col):
    config = col.decks.config_dict_for_deck_id(col.decks.id("Memory"))
    config["new"]["bury"] = config["rev"]["bury"] = True
    col.decks.update_config(config)


def test_siblings_stay_apart_in_the_deck_above(desktop, make_engine):
    col = desktop.col
    set_limits(desktop, 0, reviews=50)
    turn_on_burying(col)
    config = col.decks.get_config(col.decks.add_config_returning_id("top"))
    config["rev"]["perDay"], config["new"]["perDay"] = 2, 0
    config["new"]["bury"] = config["rev"]["bury"] = True
    col.decks.update_config(config)
    top = col.decks.by_name("Memory")
    top["conf"] = config["id"]
    col.decks.save(top)
    older = [desktop.add(f"older {i}", deck="Memory::A", days_ago=9) for i in range(2)]
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"], note["Back"] = "text", "reference"
    col.add_note(note, col.decks.id("Memory::A"))
    first, second = note.card_ids()
    col.set_deck([second], col.decks.id("Memory::B"))
    col.sched.set_due_date([*older, first], "0")
    col.sched.set_due_date([second], "1")
    col.db.execute("update cards set due = due - 2 where id in (?, ?)", *older)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    assert {c["id"]: c["day"] for c in cards} == {**dict.fromkeys(older, 0), first: 0, second: 2}


def test_a_damaged_sibling_in_another_deck_does_not_stop_the_rest(desktop, make_engine):
    col = desktop.col
    turn_on_burying(col)
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"], note["Back"] = "text", "reference"
    col.add_note(note, col.decks.id("Memory::A"))
    first, second = note.card_ids()
    col.set_deck([second], col.decks.id("Other"))
    desktop.sync(upload=True)
    engine = make_engine()
    engine.build_cards()
    with sqlite3.connect(engine._path) as db:
        db.execute("update cards set ivl = -5 where id = ?", (second,))
    assert [c["id"] for c in read_cards(engine.build_cards())[1]] == [first]


def test_a_card_left_in_the_preview_queue_is_sent(desktop, make_engine):
    card = desktop.add("previewed", deck="Memory::A")
    desktop.col.db.execute("update cards set queue = 4, due = ? where id = ?", int(time.time()), card)
    desktop.sync(upload=True)
    assert [c["id"] for c in read_cards(make_engine().build_cards())[1]] == [card]


def test_all_of_the_file_is_as_of_one_moment(desktop, make_engine, monkeypatch):
    review_card(desktop, "r")
    desktop.sync(upload=True)
    next_day = desktop.col._backend.sched_timing_today().next_day_at
    monkeypatch.setattr("anki_crosspoint_api.engine.time", SimpleNamespace(time=lambda: next_day + 60.0))
    data = make_engine().build_cards()
    assert struct.unpack_from("<I", data, 28) == (next_day,)


def test_a_higher_limit_for_today_reaches_the_reader(desktop, make_engine):
    for i in range(10):
        desktop.add(f"n{i}")
    set_limits(desktop, 2)
    today = desktop.col._backend.sched_timing_today().days_elapsed
    for name in ("Memory", "Memory::Verses"):
        deck = desktop.col.decks.by_name(name)
        deck["newLimitToday"] = {"limit": 8, "today": today}
        desktop.col.decks.save(deck)
    desktop.sync(upload=True)
    decks, cards = read_cards(make_engine().build_cards())
    assert sum(c["day"] == 0 for c in cards) == 8
    assert decks[1][2:] == (2, 200, 8, 200)


def test_card_file_holds_the_coming_days_within_the_limits(desktop, make_engine):
    config = desktop.col.decks.config_dict_for_deck_id(desktop.col.decks.id("Memory"))
    config["new"]["perDay"], config["rev"]["perDay"] = 2, 3
    desktop.col.decks.update_config(config)
    due = [review_card(desktop, f"r{i}", days_ago=40) for i in range(10)]
    new = [desktop.add(f"n{i}", days_ago=1) for i in range(5)]
    other = review_card(desktop, "other")
    desktop.col.set_deck([other], desktop.col.decks.id("Elsewhere"))
    desktop.sync(upload=True)

    decks, cards = read_cards(make_engine().build_cards())
    assert decks == [("Memory", 0xFFFF, 2, 3, 2, 3), ("Verses", 0, 2, 3, 2, 3)]
    per_day = [[c["id"] for c in cards if c["day"] == day] for day in range(7)]
    assert len({c for day in per_day for c in day}) == len(cards)
    assert {c["id"] for c in cards} == set(due + new)
    for day in per_day:
        assert len(set(day) & set(new)) <= 2
        assert len(set(day) & set(due)) <= 3
    assert len(per_day[0]) >= 3
    assert all(c["deck"] == 1 for c in cards)


def test_building_cards_leaves_the_collection_alone(desktop, make_engine):
    cards = [review_card(desktop, f"r{i}") for i in range(3)]
    desktop.sync(upload=True)
    make_engine().build_cards()
    make_engine().build_cards()
    before = [desktop.schedule(c) for c in cards]
    desktop.sync()
    assert [desktop.schedule(c) for c in cards] == before
    engine = make_engine()
    with engine._open(engine._path) as col:
        assert col.db.scalar("select count() from cards where queue = -1") == 0


def test_buttons_match_what_the_replay_does(desktop, make_engine):
    cards = [review_card(desktop, f"r{i}", days_ago=60) for i in range(4)]
    cards += [desktop.add(f"n{i}", days_ago=1) for i in range(4)]
    desktop.sync(upload=True)
    _, listed = read_cards(make_engine().build_cards())
    listed = {c["id"]: c for c in listed}
    now = just_now(desktop)
    make_engine().replay_answers([answer(c, 1 + i % 4, now + i / 100) for i, c in enumerate(cards)])
    desktop.sync()
    for i, card in enumerate(cards):
        interval = desktop.history(card)[-1][2]
        assert listed[card]["next"][i % 4] == interval
        assert listed[card]["labels"][i % 4]
        assert "\u2068" not in listed[card]["labels"][i % 4]


def test_learning_cards_due_later_today_are_included(desktop, make_engine):
    card = desktop.add("n", days_ago=1)
    now = time.time()
    if now + 900 > day_start(desktop) + DAY:
        pytest.skip("the day ends before the card is due")
    desktop.answer(card, 1, now - 5)
    desktop.answer(card, 3, now)
    desktop.sync(upload=True)
    _, cards = read_cards(make_engine().build_cards())
    assert [c["id"] for c in cards] == [card]
    assert cards[0]["kind"] == f.KIND_LEARNING
    assert cards[0]["steps_left"] == 1
    assert abs(cards[0]["due_at"] - (now + 600)) < 200


def test_content_comes_from_the_layout_or_the_template(desktop, make_engine):
    card = desktop.add("ref", "For God so loved")
    desktop.sync(upload=True)
    _, (plain,) = read_cards(make_engine().build_cards())
    assert (plain["question"], plain["answer"], plain["hint"]) == ("ref", "For God so loved", "")
    layout = CardLayout(("{Front}?",), ("{Back}",), "Back", HintRule(full_until=5))
    _, (laid_out,) = read_cards(make_engine(layouts={("Basic", "Card 1"): layout}).build_cards())
    assert (laid_out["id"], laid_out["question"], laid_out["hint"], laid_out["shown"]) == (card, "ref?", "FGsl", 4)


@pytest.mark.parametrize(
    ("note_type", "fields", "expected"),
    [
        ("Basic (type in the answer)", ("Capital of France", "Paris"), ("Capital of France", "Paris")),
        ("typed cloze", ("Paris is in {{c1::France}}", ""), ("Paris is in [...]", "Paris is in France<br/>France")),
    ],
)
def test_typed_answers_are_shown(desktop, make_engine, note_type, fields, expected):
    models = desktop.col.models
    if note_type == "typed cloze":
        model = models.copy(models.by_name("Cloze"))
        model["name"] = note_type
        model["tmpls"][0]["afmt"] = "{{cloze:Text}}<hr id=answer>{{type:cloze:Text}}"
        models.update_dict(model)
    note = desktop.col.new_note(models.by_name(note_type))
    note.fields[0], note.fields[1] = fields
    desktop.col.add_note(note, desktop.col.decks.id("Memory::Verses"))
    desktop.sync(upload=True)
    _, (card,) = read_cards(make_engine().build_cards())
    assert (card["question"], card["answer"]) == expected


def test_configuration_mistakes_are_reported(desktop, make_engine):
    desktop.add("n")
    desktop.sync(upload=True)
    with pytest.raises(EngineError, match="no deck"):
        make_engine(decks=("Nope",)).build_cards()
    with pytest.raises(EngineError, match="no field"):
        make_engine(layouts={("Basic", "Card 1"): CardLayout(("{Nope}",), ())}).build_cards()
