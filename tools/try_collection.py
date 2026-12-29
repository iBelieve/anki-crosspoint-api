"""Tries the service with a copy of a real collection, against a sync server of its own.

    python tools/try_collection.py COPY.anki2

It answers, buries, suspends, flags and marks some of the cards, and compares
the result with the same answers given in Anki. Everything stays on this
computer, in a private folder that is deleted at the end. It prints counts, never card text. Run bin/test first, which builds
the clock shim.
"""

import json
import os
import pathlib
import random
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from collections import Counter

from anki.collection import Collection

from anki_crosspoint_api.formats import Answer, write_answer_log

os.environ["TZ"] = "America/Chicago"  # one time zone for both sides
time.tzset()

src = pathlib.Path(sys.argv[1])
R = pathlib.Path(__file__).resolve().parent.parent
folder = tempfile.TemporaryDirectory()  # deleted when the program ends
W = pathlib.Path(folder.name)
TOKEN = secrets.token_hex(32)


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(u):
    for _ in range(100):
        try:
            urllib.request.urlopen(u, timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    raise SystemExit("server did not start")


sp, ap = port(), port()
url = f"http://127.0.0.1:{sp}/"
env = os.environ | {
    "SYNC_USER1": "reader:made-up",
    "SYNC_BASE": str(W / "server"),
    "SYNC_HOST": "127.0.0.1",
    "SYNC_PORT": str(sp),
    "RUST_LOG": "warn",
    "MAX_SYNC_PAYLOAD_MEGS": "2000",
}
procs = [subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env)]
problems = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name, detail, flush=True)
    if not ok:
        problems.append(name)


def call(path, data=None):
    q = urllib.request.Request(
        f"http://127.0.0.1:{ap}/api/v1/{path}", data=data, headers={"Authorization": "Bearer " + TOKEN}
    )
    t = time.time()
    with urllib.request.urlopen(q, timeout=300) as r:
        return r.read(), time.time() - t


CARD = struct.Struct("<qIHHHHHBBIBBH4i12s12s12s12s")


def parse(b):
    _, nd, nc = struct.unpack_from("<HHI", b, 4)
    base = 64 + nd * 68
    text = base + nc * 96
    out = []
    for i in range(nc):
        c = CARD.unpack_from(b, base + i * 96)
        o = text + c[1]
        q, a, h = b[o : o + c[2]], b[o + c[2] : o + c[2] + c[3]], b[o + c[2] + c[3] : o + c[2] + c[3] + c[4]]
        out.append(
            {
                "id": c[0],
                "q": q.decode(),
                "a": a.decode(),
                "h": h.decode(),
                "shown": c[5],
                "deck": c[6],
                "day": c[7],
                "kind": c[8],
                "due": c[9],
                "flags": c[11],
                "note": c[12],
                "next": c[13:17],
            }
        )
    return nd, out


def shown_today(b, cards):
    """New, learning and review cards of the first deck today, within the limits of the
    decks, as StudyQueue::survey() in crosspoint-reader counts them."""
    limits, parents = [], []
    for i in range(struct.unpack_from("<H", b, 6)[0]):
        parent, *_, new, reviews = struct.unpack_from("<HHHHH", b, 64 + i * 68 + 6)
        parents.append(parent)
        limits.append((new, reviews))
    used = [[0, 0] for _ in limits]
    counts = [0, 0, 0]
    for fresh in (False, True):
        for card in cards:
            if card["day"] > 0 or (card["kind"] == 0) != fresh:
                continue
            decks = [card["deck"]]
            while parents[decks[-1]] != 0xFFFF:
                decks.append(parents[decks[-1]])
            if decks[-1] != 0:
                continue
            if card["due"]:
                counts[1] += 1
                continue
            if any((fresh and used[d][0] >= limits[d][0]) or sum(used[d]) >= limits[d][1] for d in decks):
                continue
            for d in decks:
                used[d][0 if fresh else 1] += 1
            counts[0 if fresh else 2] += 1
    return tuple(counts)


def state(p):
    db = sqlite3.connect(p)
    db.create_collation("unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
    cards = {
        r[0]: r[1:]
        for r in db.execute(
            "select id,nid,did,ord,type,queue,due,ivl,factor,reps,lapses,left,odue,odid,flags,data from cards"
        )
    }
    notes = {r[0]: r[1:] for r in db.execute("select id,mid,tags,flds from notes")}
    logs = {r[0]: r[1:] for r in db.execute("select id,cid,ease,ivl,lastIvl,factor,time,type from revlog")}
    ok = db.execute("pragma integrity_check").fetchone()[0]
    db.close()
    return cards, notes, logs, ok


try:
    wait(url + "health")
    me = W / "me.anki2"
    shutil.copy(src, me)
    before = state(me)
    print(
        "collection:",
        len(before[0]),
        "cards,",
        len(before[1]),
        "notes,",
        len(before[2]),
        "reviews; last review",
        time.strftime("%Y-%m-%d", time.localtime(max(before[2], default=0) / 1000)),
    )
    col = Collection(str(me))
    auth = col.sync_login("reader", "made-up", url)
    col.close_for_full_sync()
    col.full_upload_or_download(auth=auth, server_usn=None, upload=True)
    col.reopen(after_full_sync=True)
    col.close()
    base = state(me)
    env2 = os.environ | {
        "TZ": "America/Chicago",
        "ANKI_SYNC_URL": url,
        "ANKI_SYNC_USERNAME": "reader",
        "ANKI_SYNC_PASSWORD": "made-up",
        "READER_TOKEN": TOKEN,
        "DATA_DIR": str(W / "data"),
        "PORT": str(ap),
        "CONFIG_PATH": str(R / "config.toml"),
        "CLOCKSHIM": str(R / "build/clockshim.so"),
    }
    procs.append(subprocess.Popen([sys.executable, "-m", "anki_crosspoint_api.app"], env=env2))
    wait(f"http://127.0.0.1:{ap}/healthz")

    raw, t1 = call("cards")
    (W / "cards1.bin").write_bytes(raw)
    _, t2 = call("cards")
    nd, cs = parse(raw)
    sid = struct.unpack_from("<I", raw, 20)[0]
    print(f"card file: {len(raw)} bytes, {nd} decks, {len(cs)} cards; first download {t1:.1f}s, next {t2:.1f}s")
    print(
        "  per day",
        sorted(Counter(c["day"] for c in cs).items()),
        "kinds new/learn/review/relearn",
        [sum(c["kind"] == k for c in cs) for k in range(4)],
    )
    print(
        "  longest question/answer/initials bytes", *(max((len(c[k].encode()) for c in cs), default=0) for k in "qah")
    )
    check("no card twice", len({c["id"] for c in cs}) == len(cs))
    check(
        "every card has a question and an answer",
        all(c["q"].strip() and c["a"].strip() for c in cs),
        sum(not (c["q"].strip() and c["a"].strip()) for c in cs),
    )
    col = Collection(str(me))
    mid = {}
    for c in cs:
        k = col.get_card(c["id"])
        mid.setdefault((k.note_type()["name"], k.template()["name"]), []).append(c)
    for (n, t), group in sorted(mid.items()):
        print(
            f"  type {n!r}/{t!r}: {len(group)} cards, {sum(bool(c['h']) for c in group)} with initials, {sum('<img' in c['q'] + c['a'] or '[sound:' in c['q'] + c['a'] for c in group)} with media"
        )
    allt = "".join(c["q"] + c["a"] + c["h"] for c in cs)
    print("  tags", dict(Counter(re.findall(r"</?([a-zA-Z0-9]+)", allt))))
    print(
        "  leftover template or entity marks",
        len(re.findall(r"\{\{|\}\}|\[\[|&[a-z#0-9]+;|javascript|function\s*\(", allt)),
    )
    print(
        "  non-ASCII characters",
        " ".join(
            f"U+{ord(x):04X}:{n}"
            for x, n in sorted(Counter(x for x in allt if ord(x) > 126 or (ord(x) < 32 and x != chr(10))).items())
        ),
    )
    root = tomllib.loads((R / "config.toml").read_text())["decks"][0]

    def node(n, name):
        if n.name == name:
            return n
        return next((x for ch in n.children if (x := node(ch, name))), None)

    tree = node(col.sched.deck_due_tree(), root)
    col.close()
    got = shown_today(raw, cs)
    want = (tree.new_count, tree.learn_count, tree.review_count)
    check("today's new/learning/review counts match Anki's deck list", got == want, f"reader {got} Anki {want}")

    # Answers: at most two thirds of today's cards, one card per note; then one of each action on other notes.
    used, pick = set(), []
    for c in cs:
        nid = base[0][c["id"]][0]
        if nid not in used:
            used.add(nid)
            pick.append(c)
    today = [c for c in pick if c["day"] == 0]
    rate = today[: min(40, len(today) * 2 // 3)]
    rest = [c for c in pick if c not in rate]
    now = int(time.time() * 1000) - 600_000
    rng = random.Random(1)
    recs = []
    ratings = {c["id"]: rng.choice([1, 2, 3, 3, 3, 4]) for c in rate}
    for i, c in enumerate(rate):
        recs.append(Answer(c["id"], now + i * 7000, 5000, ratings[c["id"]], sid))
    acts = {k: rest[i] for i, k in enumerate((6, 7, 8, 9, 10, 12)) if i < len(rest)}
    for i, (k, c) in enumerate(acts.items()):
        recs.append(Answer(c["id"], now + 400_000 + i * 1000, 0, k, sid))
    # The same ratings given in Anki itself, on another copy.
    # As the service does: work out the load of each day again for every card
    ref = W / "ref.anki2"
    shutil.copy(me, ref)
    col = Collection(str(ref))
    did = col.decks.id_for_name(root)
    col.decks.set_current(did)
    for c in rate:
        col.sched.get_queued_cards(fetch_limit=1)
        k = col.get_card(c["id"])
        k.start_timer()
        st = col._backend.get_scheduling_states(c["id"])
        col.db.execute("update cards set id = id where 0")
        col.sched.answer_card(col.sched.build_answer(card=k, states=st, rating=ratings[c["id"]] - 1))
    col.close()
    refs = state(ref)
    log = write_answer_log(recs)
    body, t = call("answers", log)
    res = json.loads(body)
    print(f"answers sent: {len(rate)} ratings {dict(Counter(ratings.values()))}, {len(acts)} actions; {t:.1f}s ->", res)
    check(
        "every rating and action was taken",
        (res["replayed"], res["actions"], res["skipped"]) == (len(rate), len(acts), 0),
    )

    def pull(name):
        p = W / name
        c = Collection(str(p))
        a = c.sync_login("reader", "made-up", url)
        c.close_for_full_sync()
        c.full_upload_or_download(auth=a, server_usn=None, upload=False)
        c.reopen(after_full_sync=True)
        c.close()
        return state(p)

    after = pull("after.anki2")
    F = [
        "nid",
        "did",
        "ord",
        "type",
        "queue",
        "due",
        "ivl",
        "factor",
        "reps",
        "lapses",
        "left",
        "odue",
        "odid",
        "flags",
        "data",
    ]
    diff = Counter()
    big = 0
    for c in rate:
        a, b = after[0][c["id"]], refs[0][c["id"]]
        for f, x, y in zip(F, a, b, strict=True):
            if x == y or (f == "due" and a[4] == b[4] and a[4] == 1 and abs(x - y) < 1200):
                continue
            if f == "data":
                try:
                    mx, my = json.loads(x), json.loads(y)
                except ValueError:
                    pass
                else:
                    if all(
                        isinstance(my.get(k), (int, float)) and abs(mx[k] - my[k]) <= 0.02 * max(1, abs(my[k]))
                        for k in ("s", "d")
                        if k in mx
                    ):
                        continue
            diff[f] += 1
            if f == "ivl":
                big = max(big, abs(x - y))
    check(
        "ratings give the same schedule as in Anki",
        not diff,
        f"different fields {dict(diff)}, largest interval difference {big} days",
    )

    def A(k):
        return after[0][acts[k]["id"]]

    def N(k):
        return [v for v in after[0].values() if v[0] == base[0][acts[k]["id"]][0]]

    tests = {
        6: lambda: A(6)[4] in (-2, -3),
        7: lambda: all(v[4] in (-1, -2, -3) for v in N(7)),
        8: lambda: A(8)[4] == -1,
        9: lambda: all(v[4] == -1 for v in N(9)),
        10: lambda: A(10)[13] & 7 != 0,
        12: lambda: "marked" in after[1][A(12)[0]][1].split(),
    }
    for k in acts:
        check(
            "action {} reached Anki".format(
                {6: "bury card", 7: "bury note", 8: "suspend card", 9: "suspend note", 10: "flag", 12: "mark"}[k]
            ),
            tests[k](),
        )
    touched = {base[0][c["id"]][0] for c in rate} | {base[0][c["id"]][0] for c in acts.values()}
    other = [i for i, v in base[0].items() if v[0] not in touched and after[0].get(i) != v]
    check("no other card changed", not other and len(after[0]) == len(base[0]), len(other))
    flds = [i for i, v in base[1].items() if after[1].get(i, (0, 0, 0))[2] != v[2]]
    tg = [i for i, v in base[1].items() if i in after[1] and sorted(after[1][i][1].split()) != sorted(v[1].split())]
    check("no note text changed", not flds, len(flds))
    check("only the marked note got a new tag", len(tg) <= 1, len(tg))
    check(
        "old reviews kept, only the new ones added",
        all(after[2].get(i) == v for i, v in base[2].items()) and len(after[2]) - len(base[2]) == len(rate),
        len(after[2]) - len(base[2]),
    )
    check("database is sound", after[3] == "ok")
    res = json.loads(call("answers", log)[0])
    again = pull("again.anki2")
    check(
        "sending the same answers again changes nothing",
        res["already_recorded"] == len(recs) and again[:3] == after[:3],
        res,
    )
    raw2, _ = call("cards")
    (W / "cards2.bin").write_bytes(raw2)
    _, cs2 = parse(raw2)
    ids0 = {c["id"] for c in cs2 if c["day"] == 0}
    back = [c for c in rate if c["id"] in ids0 and after[0][c["id"]][4] == 2]
    check("finished cards are gone from today", not back, len(back))
    check("suspended cards are gone", not {acts[k]["id"] for k in (8, 9) if k in acts} & {c["id"] for c in cs2})
    print("new card file:", len(cs2), "cards")
    # Yesterday's answers: cards that were due then, sent a day late.
    late = [c for c in cs2 if c["day"] == 0 and c["kind"] == 2 and base[0][c["id"]][0] not in touched][:5]
    yn = int(time.time() * 1000) - 86_400_000
    if late:
        body, _ = call(
            "answers", write_answer_log([Answer(c["id"], yn + i * 9000, 5000, 3, sid) for i, c in enumerate(late)])
        )
        res = json.loads(body)
        fin = pull("final.anki2")
        check(
            "yesterday's answers keep yesterday's time",
            all(
                any(cid[0] == c["id"] and abs(i - (yn + n * 9000)) < 600 for i, cid in fin[2].items())
                for n, c in enumerate(late)
            ),
            res,
        )
finally:
    for p in reversed(procs):
        p.terminate()
        p.wait()
print("RESULT", "all passed" if not problems else f"{len(problems)} failed: {problems}")
sys.exit(bool(problems))
