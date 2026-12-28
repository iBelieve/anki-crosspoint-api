"""One job on the collection, run by app.py as a process of its own.

worker answers LOG   replays an answer log and prints the counts as JSON
worker cards OUT     writes a new card file
"""

import json
import logging
import sys
from pathlib import Path

from .clock import Clock
from .config import load_config
from .engine import Engine
from .formats import read_answer_log


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    data_dir, config_path, job, path = Path(argv[1]), Path(argv[2]), argv[3], Path(argv[4])
    engine = Engine(data_dir, load_config(config_path), Clock())
    if job == "answers":
        answers, damaged = read_answer_log(path.read_bytes())
        print(json.dumps({"received": len(answers), "damaged": damaged, **engine.replay_answers(answers)}))
    elif job == "cards":
        path.write_bytes(engine.build_cards())
    else:
        raise SystemExit(f"unknown job {job!r}")


if __name__ == "__main__":
    main(sys.argv)
