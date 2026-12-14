"""Benchmark ratings per model and effort, from a private JSON file. thebees ships none: publishers restrict redistribution.

{"source": "...", "as_of": "YYYY-MM-DD", "models": {"some-model": {"high": {"index": 50, "task_usd": 1.25}}}}

`task_usd` is what the benchmark paid per task: the same work for every model, at the tokens each one needs."""
import json
import math
import os
import sys
from typing import NamedTuple

from thebees import rates


class Rating(NamedTuple):
    index: float
    task_usd: float | None


class Ratings(NamedTuple):
    source: str = ""
    as_of: str = ""
    models: dict = {}


def _path_present(path):
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def write_path():
    return os.environ.get("THEBEES_RATINGS") or os.path.expanduser("~/.config/thebees/ratings.json")


def default_path():
    if os.environ.get("THEBEES_RATINGS"):
        return os.environ["THEBEES_RATINGS"]
    primary = os.path.expanduser("~/.config/thebees/ratings.json")
    if _path_present(primary):
        return primary
    legacy = os.path.expanduser("~/.config/swarm/ratings.json")
    if _path_present(legacy):
        return legacy
    return primary


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf and value < 1e9


def parse_rating(path, model, effort, entry):
    cost = entry.get("task_usd") if isinstance(entry, dict) else None
    if not isinstance(entry, dict) or not number(entry.get("index")) or not (cost is None or number(cost)):
        raise SystemExit(f"thebees ratings: {path}: {model} at {effort} needs a numeric index, got {str(entry)[:80]}")
    return Rating(entry["index"], cost)


def normal(model):
    """Publishers write gpt-1-2 where a harness writes gpt-1.2."""
    return model.lower().replace(".", "-")


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SystemExit(f"thebees ratings: cannot read {path}: {exc}")


def load(path=None):
    path = path or default_path()
    raw = read(path)
    if raw == {}:
        return Ratings()
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, dict) or not all(isinstance(efforts, dict) for efforts in models.values()):
        raise SystemExit(f"thebees ratings: {path} needs models: {{model: {{effort: {{index, task_usd}}}}}}")
    return Ratings(
        str(raw.get("source", "")), str(raw.get("as_of", "")),
        {normal(m): {e: parse_rating(path, m, e, entry) for e, entry in efforts.items()} for m, efforts in models.items()},
    )


def load_or_warn():
    """Ratings only steer a seat pick, so a broken file must not stop it."""
    try:
        return load()
    except SystemExit as exc:
        print(f"{exc}; picking without ratings", file=sys.stderr)
        return Ratings()


def lookup(ratings, model, effort):
    """The rating of a model at an effort. An id that ends in its effort carries it. Unknown effort means no rating."""
    bare = normal((model or "").rsplit("/", 1)[-1])
    if bare in ratings.models:
        return ratings.models[bare].get(effort)
    match = rates.EFFORT.search(bare)
    if not match:
        return None
    return ratings.models.get(bare[:match.start()], {}).get(match.group(1))


def beaten_by(row, rows, *, check_roles=False):
    """The cheapest row that costs less and is rated at least as high, to the whole point, or None.

    When `check_roles` is True, a role-restricted model only beats rows whose allowed roles are a subset of its own."""
    if row["rated"] is None or row["task_usd"] is None:
        return None
    row_roles = set(row.get("roles") or ())
    better = [
        other for other in rows
        if other["rated"] is not None and other["task_usd"] is not None
        and round(other["rated"]) >= round(row["rated"]) and other["task_usd"] < row["task_usd"]
        and (
            not check_roles
            or not other.get("roles")
            or (bool(row_roles) and row_roles <= set(other["roles"]))
        )
    ]
    return min(better, key=lambda other: other["task_usd"], default=None)
