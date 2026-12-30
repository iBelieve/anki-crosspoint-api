"""All work on the Anki collection: syncing, replaying answers, choosing cards.

Runs in a worker process of its own, because it changes the process's clock.
"""

import logging
import os
import re
import secrets
import shutil
import time
from collections.abc import Container, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from anki.collection import Collection

# isort: split
# After anki.collection, because importing anki.cards first is a circular import.
from anki import hooks
from anki.cards import Card as AnkiCard
from anki.cards import CardId
from anki.consts import (
    CARD_TYPE_LRN,
    CARD_TYPE_NEW,
    CARD_TYPE_REV,
    MODEL_STD,
    QUEUE_TYPE_DAY_LEARN_RELEARN,
    QUEUE_TYPE_LRN,
    QUEUE_TYPE_MANUALLY_BURIED,
    QUEUE_TYPE_NEW,
    QUEUE_TYPE_REV,
    QUEUE_TYPE_SIBLING_BURIED,
    QUEUE_TYPE_SUSPENDED,
    REVLOG_CRAM,
    REVLOG_LRN,
    REVLOG_RESCHED,
    REVLOG_REV,
)
from anki.dbproxy import DBProxy
from anki.deck_config_pb2 import DeckConfig, DeckConfigsForUpdate
from anki.decks import DeckDict, DeckId
from anki.errors import DBError, InvalidInput, NotFoundError
from anki.latex import on_card_did_render
from anki.models import NotetypeId
from anki.scheduler.v3 import Scheduler
from anki.scheduler_pb2 import CardAnswer, SchedulingState, SchedulingStates
from anki.sync_pb2 import SyncCollectionResponse

from .clock import Clock
from .config import Config
from .content import Content, render_layout, render_templates
from .formats import (
    MAX_CARDS,
    MAX_DECKS,
    MAX_STEPS,
    RECORD_BURY_CARD,
    RECORD_BURY_NOTE,
    RECORD_FLAG_CARD,
    RECORD_MARK_NOTE,
    RECORD_SENDING,
    RECORD_SUSPEND_CARD,
    RECORD_SUSPEND_NOTE,
    RECORD_UNFLAG_CARD,
    RECORD_UNMARK_NOTE,
    REPEAT_MISSES,
    Answer,
    Card,
    CardFile,
    Deck,
    text_fits,
    write_card_file,
)

log = logging.getLogger(__name__)

# It would put an error message in place of a formula, because the finished
# images are not synced to here.
hooks.card_did_render.remove(on_card_did_render)

SECONDS_PER_DAY = 86400
# An answer older than this means the reader's clock was wrong. Replaying it
# would damage the card's history.
MAX_AGE_SECS = 365 * SECONDS_PER_DAY
SYNC_ATTEMPTS = 3
MAX_ID_SHIFT_MS = 500
KEPT_RECORDS = 100_000  # several of the longest logs that app.py accepts
RED_FLAG = 1
MARKED_TAG = "marked"  # what Anki's "Mark Note" adds
_LATEX = re.compile(r"\[(latex|\$\$?)\].+?\[/\1\]", re.IGNORECASE | re.DOTALL)
_TYPED_ANSWER = re.compile(r"\[\[type:(?:nc:)?(cloze:)?([^\]]+)\]\]")


class EngineError(Exception):
    """The work could not be done; nothing was confirmed."""


@dataclass
class ReplayResult:
    replayed: int = 0
    already_recorded: int = 0  # by an earlier upload of the same log
    history_only: int = 0  # reviewed again in Anki since, or suspended
    outdated: int = 0  # buried on an earlier day, or reviewed in Anki since
    actions: int = 0  # buried, suspended, flagged or marked on the reader
    skipped: int = 0  # the card is gone, the time cannot be right, or Anki refused it


@dataclass
class _ChosenCards:
    cards: dict[int, Card]  # by card id, in the file's order
    deck_index: dict[int, int]  # deck id to its place in the file
    notes: dict[int, int] = field(default_factory=dict)  # note id to a small number
    queues: dict[int, int] = field(default_factory=dict)  # card id to its queue when it was chosen
    options: dict[int, DeckConfig.Config] = field(default_factory=dict)  # by deck id

    def options_of(self, col: Collection, deck_id: DeckId) -> DeckConfig.Config:
        if deck_id not in self.options:
            self.options[deck_id] = _options(col.decks.get_deck_configs_for_update(deck_id))
        return self.options[deck_id]


class Engine:
    def __init__(self, data_dir: Path, config: Config, clock: Clock) -> None:
        self._data_dir = data_dir
        self._config = config
        self._clock = clock
        self._path = data_dir / "collection.anki2"

    def replay_answers(self, answers: Sequence[Answer]) -> dict[str, int]:
        """Records the answers in Anki and syncs them. Safe to repeat."""
        with self._open_synced() as col:
            for _ in range(SYNC_ATTEMPTS):
                self._pull(col)
                result = self._replay(col, answers)
                # A full upload from another device can come in between. The next
                # attempt downloads that collection and replays onto it.
                if self._sync(col) in _SYNCED:
                    log.info("answers: %s", result)
                    return asdict(result)
        raise EngineError("the sync server kept asking for a full sync")

    def build_cards(self) -> bytes:
        """The card file for the coming days, from a freshly synced collection."""
        with self._open_synced() as col:
            self._pull(col)
        # Finding a later day's cards means taking earlier ones out of the
        # queue, so that happens on a copy.
        with self._copy() as copy:
            return write_card_file(self._choose_cards(copy))

    # Syncing

    @contextmanager
    def _open(self, path: Path) -> Iterator[Collection]:
        col = Collection(str(path))
        try:
            yield col
        finally:
            col.close()

    @contextmanager
    def _copy(self) -> Iterator[Path]:
        """A copy of the collection, which must be closed. Always in the same
        place, so that a killed worker leaves nothing behind for long."""
        folder = self._data_dir / "scratch"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        try:
            yield Path(shutil.copy(self._path, folder / self._path.name))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    @contextmanager
    def _open_synced(self) -> Iterator[Collection]:
        """The collection kept for this sync account; another account starts afresh."""
        sync = self._config.sync
        account = f"{sync.url}\n{sync.username}\n"
        marker = self._data_dir / "sync-account"
        if not marker.exists() or marker.read_text() != account:
            for old in self._data_dir.glob("collection.anki2*"):
                old.unlink()
            marker.write_text(account)
        with self._open(self._path) as col:
            yield col

    def _sync(self, col: Collection) -> int:
        sync = self._config.sync
        self._auth = col.sync_login(sync.username, sync.password, sync.url)
        return col.sync_collection(self._auth, False).required

    def _pull(self, col: Collection) -> None:
        required = self._sync(col)
        if required == SyncCollectionResponse.FULL_UPLOAD:
            raise EngineError("the sync server has no collection; sync Anki with it first")
        if required not in _SYNCED:
            log.info("downloading the whole collection")
            # It may lack what was done here before. The list of finished records goes
            # with the old one: if the reader sends one again, doing it twice is better
            # than losing it.
            # This drops local changes, but only answers the reader still has.
            col.close_for_full_sync()
            try:
                col.full_upload_or_download(auth=self._auth, server_usn=None, upload=False)
            finally:
                col.reopen(after_full_sync=True)
        # Otherwise every answer would be skipped as belonging to a deleted card.
        if not _db(col).scalar("select 1 from cards limit 1"):
            raise EngineError("the collection on the sync server is empty")

    # Replaying answers

    def _replay(self, col: Collection, answers: Sequence[Answer]) -> ReplayResult:
        result = ReplayResult()
        now = time.time()
        today = col._backend.sched_timing_today().next_day_at - SECONDS_PER_DAY
        pending: dict[Answer, str] = {}
        done = self._done_records(col)
        newest: dict[int, int] = {}
        for given in answers:
            # The log is in the order of the answers. If the reader's clock was set
            # back between two on one note, the second still counts as the later one.
            # A time in the future means a fast clock; the answer was given by now.
            note_id = _db(col).scalar("select nid from cards where id = ?", given.card_id) or given.card_id
            answered_at_ms = max(min(given.answered_at_ms, int(now * 1000)), newest.get(note_id, 0) + 1)
            answer = replace(given, answered_at_ms=answered_at_ms)
            if _record_key(given) in done or self._is_recorded(col, answer) or self._is_recorded(col, given):
                result.already_recorded += 1
                newest[note_id] = answered_at_ms
            elif now - answered_at_ms / 1000 > MAX_AGE_SECS:
                log.warning("skipped: card %d answered at %d", answer.card_id, answer.answered_at_ms)
                result.skipped += 1
            elif not _db(col).scalar("select 1 from cards where id = ?", answer.card_id):
                log.warning("skipped: card %d is gone", answer.card_id)
                result.skipped += 1
            elif answer.rating in (RECORD_BURY_CARD, RECORD_BURY_NOTE) and answered_at_ms / 1000 < today:
                result.outdated += 1  # burying ends with the day it was done on
            else:
                pending[answer] = _record_key(given)
                newest[note_id] = answered_at_ms
            done.add(_record_key(given))  # a damaged log can have it twice
        if pending:
            self._replay_on_a_copy(col, pending, result)
        return result

    def _replay_on_a_copy(self, col: Collection, pending: dict[Answer, str], result: ReplayResult) -> None:
        backups = self._data_dir / "backups"
        backups.mkdir(exist_ok=True)
        col.create_backup(backup_folder=str(backups), force=True, wait_for_completion=True)
        # Every answer is saved on its own, but the clean-up comes at the end. On a
        # copy, a replay that is cut short changes nothing.
        col.close()
        try:
            with self._copy() as copy:
                with self._open(copy) as work:
                    self._replay_pending(work, pending, result)
                _move_safely(copy, self._path)
        finally:
            col.reopen()

    def _replay_pending(self, col: Collection, pending: dict[Answer, str], result: ReplayResult) -> None:
        """`pending` has the key to remember each answer by."""
        today = col._backend.sched_timing_today().next_day_at - SECONDS_PER_DAY
        in_order = sorted(pending, key=lambda a: a.answered_at_ms)
        earlier = {a: pending[a] for a in in_order if a.answered_at_ms / 1000 < today}
        if earlier:
            with self._todays_state_kept(col):
                self._replay_each(col, earlier, result)
        before = {deck["id"]: deck["mod"] for deck in col.decks.all()}
        replayed = self._replay_each(col, {a: pending[a] for a in in_order[len(earlier) :]}, result)
        # The replay dated these decks to the answers, which is right: a rename on
        # another device since then must win. But the new counts have to win over
        # the copy they were added to.
        for deck in self._decks_above(col, replayed):
            if deck["mod"] <= before.get(deck["id"], 0):  # a missing parent is created
                # save() would ignore a deck without other changes.
                deck["mod"], deck["usn"] = before[deck["id"]] + 1, -1
                col.decks.update(deck, preserve_usn=True)
        # Sync compares this time to see whether there is anything to send and whose
        # settings are newer. The replay dated it to the answers.
        _db(col).execute("update col set mod = ?", int(time.time() * 1000))

    def _replay_each(self, col: Collection, answers: dict[Answer, str], result: ReplayResult) -> list[Answer]:
        """Returns the answers that changed a schedule."""
        replayed = []
        for answer, key in answers.items():
            try:
                with self._newer_dates_kept(col, answer.card_id):
                    if answer.rating > RECORD_SENDING:
                        if self._act(col, answer):
                            result.actions += 1
                        else:
                            result.outdated += 1
                    elif self._schedule_has_moved_on(col, answer):
                        self._add_to_history(col, answer)
                        result.history_only += 1
                    else:
                        self._answer_beside_damaged(col, answer)
                        result.replayed += 1
                        replayed.append(answer)
                self._remember(col, key)
            except (InvalidInput, NotFoundError):
                # Trying again would fail again and block every later answer.
                log.exception("skipped: card %d answered at %d", answer.card_id, answer.answered_at_ms)
                result.skipped += 1
            except DBError:
                # Skip only for a damaged card. After a full disk, for example, the
                # reader has to keep its answers.
                if not self._is_damaged(col, answer.card_id):
                    raise
                log.exception("skipped: card %d is damaged; use Check Database in Anki", answer.card_id)
                result.skipped += 1
        return replayed

    def _can_read(self, col: Collection, card_id: int) -> bool:
        try:
            col.get_card(CardId(card_id))
        except DBError:
            # Fails as well if the trouble is not with this card.
            _db(col).all("select * from cards where id = ?", card_id)
            log.warning("card %d is damaged; use Check Database in Anki", card_id)
            return False
        return True

    def _is_damaged(self, col: Collection, card_id: int) -> bool:
        try:
            card = col.get_card(CardId(card_id))
            note = col._backend.get_note(card.nid)  # card.note() needs the note type
        except NotFoundError:
            return True
        except DBError:
            # Fails as well if the trouble is not with this card.
            _db(col).all("select * from cards where id = ?", card_id)
            _db(col).all("select n.* from notes n, cards c where n.id = c.nid and c.id = ?", card_id)
            return True
        note_type = col.models.get(NotetypeId(note.notetype_id))
        return note_type is None or (note_type["type"] == MODEL_STD and card.ord >= len(note_type["tmpls"]))

    @contextmanager
    def _newer_dates_kept(self, col: Collection, card_id: int) -> Iterator[None]:
        """The replay dates a note and its cards to the answer. One that was already
        changed after that keeps its date, or an older change from a device that has
        not synced yet would replace it."""
        note_id = _db(col).scalar("select nid from cards where id = ?", card_id)
        dates = {
            "notes": _db(col).all("select id, mod from notes where id = ?", note_id),
            "cards": _db(col).all("select id, mod from cards where nid = ?", note_id),
        }
        try:
            yield
        finally:
            for table, rows in dates.items():
                for row_id, mod in rows:
                    _db(col).execute(f"update {table} set mod = ? where id = ? and mod < ?", mod, row_id, mod)

    @contextmanager
    def _todays_state_kept(self, col: Collection) -> Iterator[None]:
        """For answers from earlier days: they reset the decks' daily counts and
        bury siblings, which by now would have come back."""
        decks = col.decks.all()
        cards = {row[0]: row[1:] for row in _db(col).all("select id, queue, mod, usn, flags from cards")}
        buried = set(self._buried(col))
        # Anki remembers which day it is until that day ends, so it would not
        # notice the clock going back.
        col.close()
        col.reopen()
        yield
        for deck in decks:
            if deck != col.decks.get(deck["id"]):
                # With its old date, so that newer counts from a device that has
                # not synced yet still win.
                col.decks.update(deck, preserve_usn=True)
        # Siblings of the answered cards. With their old dates too, so that a review
        # on a device that has not synced yet still wins.
        newly_buried = [card_id for card_id in self._buried(col) if card_id not in buried]
        for card_id in newly_buried:
            changed_at = _db(col).scalar("select mod from cards where id = ?", card_id)
            col.sched.unbury_cards([card_id])
            queue, mod, usn, flags = cards[card_id]
            if _db(col).scalar("select 1 from revlog where cid = ? and usn = -1", card_id):
                queue, mod, usn = col.get_card(card_id).queue, changed_at, -1  # answered as well
            elif _db(col).scalar("select flags from cards where id = ?", card_id) != flags:
                usn = -1  # flagged as well, which Anki does not date
            _db(col).execute("update cards set queue = ?, mod = ?, usn = ? where id = ?", queue, mod, usn, card_id)

    def _buried(self, col: Collection) -> list[CardId]:
        return _db(col).list(
            f"select id from cards where queue in ({QUEUE_TYPE_MANUALLY_BURIED}, {QUEUE_TYPE_SIBLING_BURIED})"
        )

    def _decks_above(self, col: Collection, answers: Sequence[Answer]) -> list[DeckDict]:
        ids: dict[DeckId, None] = {}
        for answer in answers:
            deck_id = _db(col).scalar("select did from cards where id = ?", answer.card_id)
            if deck_id not in ids:
                ids |= dict.fromkeys([deck_id, *(DeckId(parent["id"]) for parent in col.decks.parents(deck_id))])
        return [deck for deck_id in ids if (deck := col.decks.get(deck_id)) is not None]

    def _is_recorded(self, col: Collection, answer: Answer) -> bool:
        # See _free_review_id().
        return bool(
            _db(col).scalar(
                "select 1 from revlog where id between ? and ? and cid = ? and ease = ?",
                answer.answered_at_ms,
                answer.answered_at_ms + MAX_ID_SHIFT_MS,
                answer.card_id,
                answer.rating,
            )
        )

    def _free_review_id(self, col: Collection, answer: Answer) -> int:
        """The time in milliseconds, or the next one that no other review has as its id.

        Anki would use its newest id plus one, which could not be recognised later."""
        review_id = answer.answered_at_ms
        while _db(col).scalar("select 1 from revlog where id = ?", review_id):
            review_id += 1
        return review_id

    def _schedule_has_moved_on(self, col: Collection, answer: Answer) -> bool:
        queue = _db(col).scalar("select queue from cards where id = ?", answer.card_id)
        return queue == QUEUE_TYPE_SUSPENDED or self._reviewed_since(col, answer.card_id, answer.answered_at_ms)

    def _reviewed_since(self, col: Collection, card_id: int, at_ms: int) -> bool:
        # RESCHED is a manual due date or reset. Rescheduling by FSRS has its own
        # type and does not count: nobody looked at the card. Neither does cramming
        # in a filtered deck that leaves the schedule alone; it has no factor. Neither
        # do the reviews that this replay added (usn -1, as everything else is synced):
        # they come in order, but the id of an earlier one can have been shifted.
        newer = _db(col).scalar(
            f"select 1 from revlog where cid = ? and id > ? and usn != -1 "
            f"and (type = {REVLOG_RESCHED} or (ease > 0 and not (type = {REVLOG_CRAM} and factor = 0)))",
            card_id,
            at_ms,
        )
        return bool(newer)

    def _answer_beside_damaged(self, col: Collection, answer: Answer) -> None:
        """Anki may bury the other cards of the note, and fails if one is damaged."""
        try:
            self._answer(col, answer)
        except DBError:
            siblings = _db(col).list(
                "select id from cards where nid = (select nid from cards where id = ?)", answer.card_id
            )
            damaged = _id_list([i for i in siblings if self._is_damaged(col, i)])
            if damaged == "()" or self._is_damaged(col, answer.card_id):
                raise
            # Hide them from Anki meanwhile.
            _db(col).execute(f"update cards set nid = -nid where id in {damaged}")
            try:
                self._answer(col, answer)
            finally:
                _db(col).execute(f"update cards set nid = -nid where id in {damaged}")

    def _answer(self, col: Collection, answer: Answer) -> None:
        answered_at_ms = self._free_review_id(col, answer)
        with self._clock.at(answered_at_ms / 1000):
            # The answer was given in the home deck. In a filtered deck it could be
            # a mere preview by now.
            home = _db(col).scalar("select odid from cards where id = ?", answer.card_id)
            if home:
                col.set_deck([CardId(answer.card_id)], home)
            # Anki spreads due dates over the days only while it has a study queue. But
            # with one it would only accept the card on top, so drop it again.
            assert isinstance(col.sched, Scheduler)
            try:
                col.sched.get_queued_cards()
            except (InvalidInput, NotFoundError, DBError):
                log.exception("no study queue: something is wrong in the deck last used in Anki")
            states = col._backend.get_scheduling_states(answer.card_id)
            _db(col).execute("update cards set id = id where 0")
            col._backend.answer_card(
                CardAnswer(
                    card_id=answer.card_id,
                    current_state=states.current,
                    new_state=_next_states(states)[answer.rating - 1],
                    rating=CardAnswer.Rating.ValueType(answer.rating - 1),
                    answered_at_millis=answered_at_ms,
                    milliseconds_taken=self._taken(col, answer),
                )
            )

    def _act(self, col: Collection, answer: Answer) -> bool:
        """Does what Anki's own command of that name does. False if that is outdated.

        A change made in Anki meanwhile does not count against it: whoever made it
        could not know about the action yet."""
        kind, at_ms = answer.rating, answer.answered_at_ms
        card = col.get_card(CardId(answer.card_id))
        note_id = card.nid
        whole_note = kind in (RECORD_BURY_NOTE, RECORD_SUSPEND_NOTE)
        cards = [card.id]
        if whole_note:
            cards = [i for i in col.card_ids_of_note(note_id) if self._can_read(col, i)]
        # Dated to when it was done, so that a later change on a device that has not
        # synced yet wins.
        with self._clock.at(at_ms / 1000):
            if kind in (RECORD_BURY_CARD, RECORD_BURY_NOTE):
                # Somebody already studies the others again.
                cards = [card_id for card_id in cards if not self._reviewed_since(col, card_id, at_ms)]
                if not cards:
                    return False
                col.sched.bury_cards(cards)
            elif kind in (RECORD_SUSPEND_CARD, RECORD_SUSPEND_NOTE):
                col.sched.suspend_cards(cards)
            elif kind in (RECORD_FLAG_CARD, RECORD_UNFLAG_CARD):
                col.set_user_flag_for_cards(RED_FLAG if kind == RECORD_FLAG_CARD else 0, cards)
            elif kind == RECORD_MARK_NOTE:
                col.tags.bulk_add([note_id], MARKED_TAG)
            elif kind == RECORD_UNMARK_NOTE:
                col.tags.bulk_remove([note_id], MARKED_TAG)
        return True

    # What was done for the reader's records, so that sending a log again changes
    # nothing. Answers can also be found in Anki's history, but not actions, nor an
    # answer whose time had to be changed. The list is a table of its own in the
    # collection file, so both always change together. Anki does not sync it.

    def _done_records(self, col: Collection) -> set[str]:
        _db(col).execute("create table if not exists crosspoint_done (record text not null unique)")
        return set(_db(col).list("select record from crosspoint_done"))

    def _remember(self, col: Collection, key: str) -> None:
        _db(col).execute("insert or ignore into crosspoint_done values (?)", key)
        _db(col).execute(
            "delete from crosspoint_done where rowid <= (select max(rowid) from crosspoint_done) - ?", KEPT_RECORDS
        )

    def _taken(self, col: Collection, answer: Answer) -> int:
        card = col.get_card(CardId(answer.card_id))
        # A card can be left in a deck that another device deleted.
        if col.decks.get(card.current_deck_id(), default=False) is None:
            return answer.taken_ms
        return min(answer.taken_ms, card.time_limit())

    def _add_to_history(self, col: Collection, answer: Answer) -> None:
        """Adds the review without touching the card's schedule."""
        older = _db(col).first(
            "select ivl, factor from revlog where cid = ? and id < ? order by id desc limit 1",
            answer.card_id,
            answer.answered_at_ms,
        )
        interval, factor = older or (0, 0)
        _db(col).execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) "
            "values (?, ?, -1, ?, ?, ?, ?, ?, ?)",
            self._free_review_id(col, answer),
            answer.card_id,
            answer.rating,
            interval,
            interval,
            factor,
            self._taken(col, answer),
            REVLOG_REV if interval > 0 else REVLOG_LRN,
        )

    # Choosing cards

    def _choose_cards(self, path: Path) -> CardFile:
        """Uses up the collection at `path`."""
        now = time.time()
        # All as of now, even if a new day starts meanwhile.
        with self._clock.at(now), self._open(path) as col:
            first_day_start = col._backend.sched_timing_today().next_day_at - SECONDS_PER_DAY
            listed = [self._deck_id(col, name) for name in self._config.decks]
            # A deck under another listed one is already part of it.
            roots = [i for i in dict.fromkeys(listed) if not any(p["id"] in listed for p in col.decks.parents(i))]
            self._delete_unusable_cards(col, roots)
            # Cards borrowed by filtered decks go back to their own decks first.
            for deck in col.decks.all():
                if deck["dyn"]:
                    col.sched.empty_filtered_deck(DeckId(deck["id"]))
            decks, deck_index = self._deck_table(col, roots)
        unchanged = Path(shutil.copy(path, path.with_name("subdecks.anki2")))

        chosen = _ChosenCards({}, deck_index)
        days: dict[int, int] = {}  # of all cards found, also those that the file has no room for
        with self._open(path) as col:
            learn_ahead_secs = col.get_preferences().scheduling.learn_ahead_secs
            new_ignores_review_limit = bool(col.get_config("newCardsIgnoreReviewLimit", False))
            # Anki's option "Limits start from top".
            limits_from_top = bool(col.get_config("applyAllParentLimits", False))
            for day, day_start in self._each_day(col, first_day_start, now):
                found: dict[int, SchedulingStates] = {}
                for root in roots:
                    found |= self._queue(col, root)
                    if day == 0:
                        found |= self._later_today(col, root, found)
                for card_id, states in found.items():
                    days[card_id] = day
                    chosen.queues[card_id] = col.get_card(CardId(card_id)).queue
                    if len(chosen.cards) < MAX_CARDS:
                        chosen.cards[card_id] = self._card(col, card_id, states, day, day_start, chosen)
                _suspend(col, found)
        subdecks = [DeckId(i) for i in deck_index if i not in roots]
        if subdecks and not limits_from_top:
            with self._open(unchanged) as col:
                self._add_cards_of_subdecks(col, subdecks, chosen, days, first_day_start, now)

        cards = list(chosen.cards.values())
        if len(days) > MAX_CARDS:
            log.warning("leaving out %d cards over the limit", len(days) - MAX_CARDS)
        log.info("card file: %d cards", len(cards))
        # Only if needed: the reader finds the deck being studied by its number.
        if len(decks) > MAX_DECKS:
            decks, cards = _without_unused_decks(decks, cards)
        if len(decks) > MAX_DECKS:
            raise EngineError(f"{len(decks)} decks are more than the reader's {MAX_DECKS}")
        return CardFile(
            set_id=secrets.randbelow(0xFFFFFFFF) + 1,
            created_at=int(now),
            first_day_start=first_day_start,
            day_count=self._config.days,
            learn_ahead_secs=learn_ahead_secs,
            new_ignores_review_limit=new_ignores_review_limit,
            decks=decks,
            cards=cards,
        )

    def _each_day(self, col: Collection, first_day_start: int, now: float) -> Iterator[tuple[int, int]]:
        """Each day's number and start, with Anki's clock set to that day."""
        for day in range(self._config.days):
            day_start = first_day_start + day * SECONDS_PER_DAY
            with self._clock.at(now if day == 0 else day_start + SECONDS_PER_DAY // 2):
                # Brings back what was buried until this day.
                col._backend.sched_timing_today()
                yield day, day_start

    def _add_cards_of_subdecks(
        self,
        col: Collection,
        subdecks: Sequence[DeckId],
        chosen: _ChosenCards,
        above: dict[int, int],
        first_day_start: int,
        now: float,
    ) -> None:
        """Adds the cards that a deck shows when it is opened on its own, within its own
        limits, but that the deck above it has no room for that day. `above` has the day
        of each card of that one.

        They go after all cards of that one, so that the reader does not count them for
        it. One that it shows on a later day only gets the earlier day."""
        taken: set[int] = set()
        for day, day_start in self._each_day(col, first_day_start, now):
            seen = [card_id for card_id, shown in above.items() if shown == day and card_id not in taken]
            # Not a sibling that the deck above shows on the day after the card that buries
            # it: with room left, that deck would then show both on the same day.
            buried: set[int] = set()
            for card_id, shown in above.items():
                if shown >= day:
                    for sibling in _siblings_it_buries(col, card_id, chosen):
                        if shown == day or above.get(sibling) == shown + 1:
                            buried.add(sibling)
            _bury(col, buried.difference(seen))
            for deck_id in subdecks:
                found = self._queue(col, deck_id)
                for card_id, states in found.items():
                    earlier = chosen.cards.get(card_id)
                    if len(chosen.cards) < MAX_CARDS if earlier is None else earlier.day > day:
                        chosen.cards[card_id] = self._card(col, card_id, states, day, day_start, chosen)
                siblings = [_siblings_it_buries(col, card_id, chosen) for card_id in found]
                _bury(col, set().union(*siblings) - found.keys())
                seen += found
            _suspend(col, seen)
            taken.update(seen)

    def _queue(self, col: Collection, root: DeckId) -> dict[int, SchedulingStates]:
        """What Anki would show now, in Anki's order and within its limits."""
        col.decks.set_current(root)
        assert isinstance(col.sched, Scheduler)
        queued = col.sched.get_queued_cards(fetch_limit=MAX_CARDS)
        return {q.card.id: q.states for q in queued.cards}

    def _delete_unusable_cards(self, col: Collection, roots: Sequence[DeckId]) -> None:
        """Takes the cards that the reader cannot show out of this copy, before Anki
        counts them for a day's limit or fails to read one."""
        decks = _id_list([deck_id for root in roots for deck_id in col.decks.deck_and_child_ids(root)])
        reasons: dict[str, list[int]] = {}
        for card_id in _db(col).list(
            f"select id from cards where queue != {QUEUE_TYPE_SUSPENDED} and (did in {decks} or odid in {decks})"
        ):
            if reason := self._why_unusable(col, card_id):
                reasons.setdefault(reason, []).append(card_id)
        if lost := _db(col).list("select id from cards where odid != 0 and odid not in (select id from decks)"):
            reasons["home deck is gone; use Check Database in Anki"] = lost
        for reason, ids in reasons.items():
            log.warning("left out %d cards: %s, such as %s", len(ids), reason, ids[:5])
            _db(col).execute(f"delete from cards where id in {_id_list(ids)}")

    def _why_unusable(self, col: Collection, card_id: int) -> str | None:
        damaged = "damaged; use Check Database in Anki"
        if self._is_damaged(col, card_id):
            return damaged
        card = col.get_card(CardId(card_id))
        if len(card.note().fields) != len(card.note_type()["flds"]):
            return damaged
        content = self._content(card)
        if not (content.question and content.answer):
            return "a side without text"
        if _LATEX.search(content.question) or _LATEX.search(content.answer):
            return "LaTeX"
        return None if text_fits(content) else "too much text"

    def _later_today(self, col: Collection, root: DeckId, seen: Container[int]) -> dict[int, SchedulingStates]:
        """Learning cards due later today, which Anki's queue leaves out until then."""
        ids = _db(col).list(
            f"select id from cards where queue = {QUEUE_TYPE_LRN} "
            f"and did in {_id_list(col.decks.deck_and_child_ids(root))} order by due"
        )
        return {i: col._backend.get_scheduling_states(i) for i in ids if i not in seen}

    def _card(
        self,
        col: Collection,
        card_id: int,
        states: SchedulingStates,
        day: int,
        day_start: int,
        chosen: _ChosenCards,
    ) -> Card:
        card = col.get_card(CardId(card_id))
        content = self._content(card)
        chosen.queues.setdefault(card_id, card.queue)
        options = chosen.options_of(col, card.did)
        again = states.again.normal  # a review at once if there are no relearning steps
        steps = options.learn_steps if card.type in (CARD_TYPE_NEW, CARD_TYPE_LRN) else options.relearn_steps
        repeats = self._repeats(col, card, states, len(steps) if card.type == CARD_TYPE_NEW else card.left % 1000)
        # The trial answers all come on one day, and the reader knows only so many steps.
        if len(steps) > MAX_STEPS or any(minutes * 60 >= SECONDS_PER_DAY for minutes in steps):
            repeats = []
        return Card(
            card_id=card_id,
            deck=chosen.deck_index[card.did],
            day=day,
            kind=card.type,
            question=content.question,
            answer=content.answer,
            hint=content.hint,
            hint_shown_chars=content.hint_shown_chars,
            hint_on_request=content.hint_on_request,
            answer_replaces_question=content.answer_replaces_question,
            next=[_interval(state) for state in _next_states(states)],
            labels=[_clean_label(label) for label in col._backend.describe_next_states(states)],
            due_at=card.due if card.queue == QUEUE_TYPE_LRN and (day == 0 or card.due >= day_start) else 0,
            steps_left=card.left % 1000,
            # Anki's note ids do not fit; a number per note is enough to match siblings.
            note=chosen.notes.setdefault(card.nid, len(chosen.notes)) & 0xFFFF,
            flagged=card.user_flag() != 0,
            marked=card.note().has_tag(MARKED_TAG),
            suspended_by_again=(again.review.leeched or again.relearning.review.leeched)
            and options.leech_action == DeckConfig.Config.LEECH_ACTION_SUSPEND,
            repeats=repeats,
        )

    def _repeats(
        self, col: Collection, card: AnkiCard, states: SchedulingStates, steps_left: int
    ) -> list[tuple[int, int]]:
        """Card.repeats, which the reader cannot work out. Tries the coming answers on this copy."""

        def answer(rating: int) -> SchedulingStates:
            col._backend.answer_card(
                CardAnswer(
                    card_id=card.id,
                    current_state=states.current,
                    new_state=_next_states(states)[rating - 1],
                    rating=CardAnswer.Rating.ValueType(rating - 1),
                    answered_at_millis=int(time.time() * 1000),
                    milliseconds_taken=0,
                )
            )
            return col._backend.get_scheduling_states(card.id)

        first = states
        repeats: list[tuple[int, int]] = []
        try:
            for misses in range(REPEAT_MISSES):
                # Rolling back is much faster than undoing, and drops Anki's caches as well.
                col._backend.db_begin()
                try:
                    # With a study queue, Anki accepts only the card on top. This drops the queue.
                    _db(col).execute("update cards set id = id where 0")
                    for _ in range(misses):
                        states = answer(1)
                    if misses:
                        now = col.get_card(card.id)
                        if now.queue in (QUEUE_TYPE_SUSPENDED, QUEUE_TYPE_REV):
                            break  # a leech, or there are no steps
                        steps_left = now.left % 1000
                    for _ in range(steps_left - 1):
                        if _interval(states.good) >= 0:
                            break  # the deck has fewer steps now
                        states = answer(3)
                    repeats.append((max(0, _interval(states.good)), max(0, _interval(states.easy))))
                finally:
                    col._backend.db_rollback()
                    states = first
        except (DBError, InvalidInput, NotFoundError) as error:
            log.warning("card %d: cannot tell what follows a miss: %s", card.id, error)
        return repeats

    def _content(self, card: AnkiCard) -> Content:
        note_type, template = str(card.note_type()["name"]), str(card.template()["name"])
        layout = self._config.layouts.get((note_type, template))
        if layout is None:
            output = card.render_output()
            return render_templates(output.question_text, self._with_typed_answer(card, output.answer_text))
        fields = dict(card.note().items())
        missing = layout.field_names() - fields.keys()
        if missing:
            raise EngineError(f"note type {note_type!r} has no field {sorted(missing)}; check config.toml")
        return render_layout(layout, fields, card.ivl if card.type == CARD_TYPE_REV else 0)

    def _with_typed_answer(self, card: AnkiCard, html: str) -> str:
        """Anki's window fills in {{type:Field}} itself; often it is the only answer."""
        fields = dict(card.note().items())

        def fill(match: re.Match[str]) -> str:
            text = fields.get(match[2], "")
            return card.col.extract_cloze_for_typing(text, card.ord + 1) if match[1] else text

        return _TYPED_ANSWER.sub(fill, html)

    def _deck_id(self, col: Collection, name: str) -> DeckId:
        deck_id = col.decks.id_for_name(name)
        if deck_id is None:
            raise EngineError(f"the collection has no deck named {name!r}")
        if col.decks.is_filtered(deck_id):
            raise EngineError(f"{name!r} is a filtered deck; name the decks that its cards come from")
        return deck_id

    def _deck_table(self, col: Collection, roots: Sequence[DeckId]) -> tuple[list[Deck], dict[int, int]]:
        decks: list[Deck] = []
        index: dict[int, int] = {}
        for root in roots:
            # Sorted by name, so parents come first.
            names = sorted(
                (col.decks.name(i), i) for i in col.decks.deck_and_child_ids(root) if not col.decks.is_filtered(i)
            )
            for name, deck_id in names:
                if deck_id in index:
                    continue
                parents = [index[p["id"]] for p in col.decks.parents(deck_id) if p["id"] in index]
                index[deck_id] = len(decks)
                decks.append(self._deck(col, deck_id, name, parents[-1] if parents else None))
        return decks, index

    def _deck(self, col: Collection, deck_id: DeckId, name: str, parent: int | None) -> Deck:
        update = col.decks.get_deck_configs_for_update(deck_id)
        current = update.current_deck
        config = _options(update)
        limits = current.limits
        new = limits.new if limits.HasField("new") else config.new_per_day
        reviews = limits.review if limits.HasField("review") else config.reviews_per_day
        new_first_day = limits.new_today if limits.new_today_active else new
        reviews_first_day = limits.review_today if limits.review_today_active else reviews
        # Less what was studied today. Custom Study raises the limits by lowering
        # these counts below zero.
        today = col._backend.sched_timing_today().days_elapsed
        deck = col.decks.get(deck_id)
        assert deck is not None
        done_new, done_reviews = (count if day == today else 0 for day, count in (deck["newToday"], deck["revToday"]))
        if not col.get_config("newCardsIgnoreReviewLimit", False):
            done_reviews += done_new
        return Deck(
            name=name.rsplit("::", 1)[-1],
            parent=parent,
            new_per_day=new,
            reviews_per_day=reviews,
            new_first_day=max(0, new_first_day - done_new),
            reviews_first_day=max(0, reviews_first_day - done_reviews),
            learn_steps=[round(minutes * 60) for minutes in config.learn_steps],
            relearn_steps=[round(minutes * 60) for minutes in config.relearn_steps],
            bury_new=config.bury_new,
            bury_reviews=config.bury_reviews,
            bury_interday_learning=config.bury_interday_learning,
        )


_SYNCED = (SyncCollectionResponse.NO_CHANGES, SyncCollectionResponse.NORMAL_SYNC)


def _record_key(answer: Answer) -> str:
    return f"{answer.card_id} {answer.answered_at_ms} {answer.rating}"


def _suspend(col: Collection, card_ids: Iterable[int]) -> None:
    """Out of the way, so that the next day brings the next cards."""
    if ids := [CardId(card_id) for card_id in dict.fromkeys(card_ids)]:
        col.sched.suspend_cards(ids)


def _bury(col: Collection, card_ids: Iterable[int]) -> None:
    if ids := [CardId(card_id) for card_id in card_ids]:
        col.sched.bury_cards(ids, manual=False)


def _options(update: DeckConfigsForUpdate) -> DeckConfig.Config:
    """A deck can name options that are gone; Anki then uses the defaults."""
    options: dict[int, DeckConfig.Config] = {c.config.id: c.config.config for c in update.all_config}
    return options.get(update.current_deck.config_id, update.defaults.config)


def _siblings_it_buries(col: Collection, card_id: int, chosen: _ChosenCards) -> set[int]:
    """What Anki buries once this card is answered, in the listed decks."""
    card = col.get_card(CardId(card_id))
    options = chosen.options_of(col, card.did)
    # In the order in which Anki brings cards. One never buries a kind before its own.
    kinds = (
        (QUEUE_TYPE_LRN, False),
        (QUEUE_TYPE_DAY_LEARN_RELEARN, options.bury_interday_learning),
        (QUEUE_TYPE_REV, options.bury_reviews),
        (QUEUE_TYPE_NEW, options.bury_new),
    )
    order = [int(queue) for queue, _ in kinds]
    queue = chosen.queues.get(card_id, card.queue)
    first = order.index(queue) if queue in order else 0  # Anki treats a previewed card as learning
    queues = [int(queue) for queue, buries in kinds[first:] if buries]
    if not queues:
        return set()
    return set(
        _db(col).list(
            f"select id from cards where nid = ? and id != ? and queue in {_id_list(queues)} "
            f"and did in {_id_list(list(chosen.deck_index))}",
            card.nid,
            card_id,
        )
    )


def _without_unused_decks(decks: Sequence[Deck], cards: Sequence[Card]) -> tuple[list[Deck], list[Card]]:
    """Keeps the decks that have cards, and the decks above them for their limits."""
    used: set[int] = set()
    for number in {card.deck for card in cards}:
        above: int | None = number
        while above is not None:
            used.add(above)
            above = decks[above].parent
    renumbered = {old: new for new, old in enumerate(sorted(used))}
    kept = [replace(decks[old], parent=renumbered.get(decks[old].parent)) for old in renumbered]  # type: ignore[arg-type]
    return kept, [replace(card, deck=renumbered[card.deck]) for card in cards]


def _move_safely(new: Path, path: Path) -> None:
    """Replaces `path` so that a power cut leaves the old or the new file, whole."""
    _flush(new)
    os.replace(new, path)
    _flush(path.parent)


def _flush(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _db(col: Collection) -> DBProxy:
    assert col.db is not None  # only while closed
    return col.db


def _id_list(ids: Sequence[int]) -> str:
    return "(" + ",".join(str(int(i)) for i in ids) + ")"


def _next_states(states: SchedulingStates) -> list[SchedulingState]:
    return [states.again, states.hard, states.good, states.easy]


def _interval(state: SchedulingState) -> int:
    """Days if positive, seconds if negative, as the card file wants them."""
    if state.WhichOneof("kind") == "filtered":
        filtered = state.filtered
        if filtered.WhichOneof("kind") != "rescheduling":
            return 0
        normal = filtered.rescheduling.original_state
    else:
        normal = state.normal
    kind = normal.WhichOneof("kind")
    if kind == "review":
        return max(1, normal.review.scheduled_days)
    if kind == "learning":
        return -max(1, normal.learning.scheduled_secs)
    if kind == "relearning":
        return -max(1, normal.relearning.learning.scheduled_secs)
    return 0


def _clean_label(label: str) -> str:
    """Drops the invisible direction marks Anki puts around numbers."""
    return label.replace("\u2068", "").replace("\u2069", "")
