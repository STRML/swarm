"""Seat and model config for `swarm spawn` and `swarm worker`.

Reads $SWARM_CONFIG, else ~/.config/swarm/config.yaml (falling back to ~/.config/messagebus/swarm.yaml
if present). Without a file, built-in default seats apply.
"""
import hashlib
import json
import math
import os
import re
import shlex

import yaml

from swarm import blocks, rates, ratings, store

DEFAULT_CLAUDE_FLAGS = (
    "--permission-mode acceptEdits --allowedTools Edit Write Read Glob Grep "
    "Bash(git:*) Bash(gh:*) Bash(swarm:*) Bash(python:*) Bash(pytest:*) Bash(ls:*) "
    "Bash(cat:*) Bash(mkdir:*)"
)
KINDS = ("claude", "codex", "omp", "agy", "cmd")
DEFAULT_SEATS = {
    "claude": {"kind": "claude", "launcher": ["claude"]},
    "codex": {"kind": "codex"},
    "omp": {"kind": "omp"},
    "agy": {"kind": "agy", "command": ["agy"]},
    "cmd": {"kind": "cmd"},
}


def config_path():
    if os.environ.get("SWARM_CONFIG"):
        return os.environ["SWARM_CONFIG"]
    primary = os.path.expanduser("~/.config/swarm/config.yaml")
    if os.path.exists(primary):
        return primary
    legacy = os.path.expanduser("~/.config/messagebus/swarm.yaml")
    return legacy if os.path.exists(legacy) else primary


def read_file(path):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def load(path=None):
    raw = read_file(path or config_path())
    seats = dict(raw.get("seats") or DEFAULT_SEATS)
    seats.setdefault("cmd", DEFAULT_SEATS["cmd"])
    for name, entry in seats.items():
        if entry.get("kind") not in KINDS:
            raise SystemExit(f"swarm config: seat '{name}' has kind {entry.get('kind')!r}; use one of {KINDS}")
    return {
        "seats": seats,
        "stall_minutes": stall_minutes(raw),
        "alert_command": alert_command(raw),
        "picker": raw.get("picker"),
        "models": raw.get("models") or [],
        "roles": raw.get("roles") or {},
        "rates": rates.parse(raw.get("rates") or {}),
        "ratings_key_command": key_command(raw.get("ratings_key_command")),
        "unknown_score": float(raw.get("unknown_score", 0)),
        "spread_penalty": float(raw.get("spread_penalty", 10)),
        "pareto_weight": float(raw.get("pareto_weight", 30)),
        "pareto_margin": float(raw.get("pareto_margin", 5)),
        "claude_flags": shlex.split(raw.get("claude_flags") or DEFAULT_CLAUDE_FLAGS),
    }


def stall_minutes(raw=None):
    raw = read_file(config_path()) if raw is None else raw
    value = raw.get("stall_minutes", store.DEFAULT_STALL_MINUTES)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise SystemExit("swarm config: stall_minutes must be a finite non-negative number")
    return value


def alert_command(raw):
    value = raw.get("alert_command")
    if value is not None and not (isinstance(value, list) and value and all(isinstance(word, str) for word in value)):
        raise SystemExit("swarm config: alert_command must be a nonempty list of command arguments")
    return value


def key_command(value):
    if value is not None and not (isinstance(value, list) and value and all(isinstance(word, str) for word in value)):
        raise SystemExit("swarm config: ratings_key_command must be a list of words, such as [my-secret-tool, get, some-key]")
    return value


def writes(seat_cfg):
    return seat_cfg.get("writes", seat_cfg["kind"] != "agy")


def seat_score(cfg, scores, name):
    value = scores.get(name)
    if value == "throttled":
        return None
    return cfg["unknown_score"] if value is None else float(value)


def pool(cfg, name):
    """The quota pool a seat draws from. Seats sharing one subscription name the same pool."""
    return (cfg["seats"].get(name) or {}).get("pool", name)


def block_keys(cfg, name, model=None):
    entry = cfg["seats"][name]
    account = pool(cfg, name)
    if "pool" in entry:
        billing = blocks.Key("pool", account)
    else:
        kind = entry["kind"]
        launcher_field = {"claude": "launcher", "codex": "launcher", "agy": "command"}.get(kind)
        launcher = tuple(entry.get(launcher_field) or [kind])
        fingerprint = hashlib.sha256(repr((kind, launcher)).encode()).hexdigest()[:20]
        billing = blocks.Key("pool", account, fingerprint)
    return blocks.Key("seat", name), billing, blocks.Key("plan", name, model or "")


def block_inventory(cfg, name):
    auth, billing, _ = block_keys(cfg, name)
    return auth, billing, *blocks.plan_keys(name)


def applicable_marks(cfg, seat_name, model, marks):
    if not any(key.scope == "plan" for key, _ in marks):
        return marks
    actual = resolve_model(cfg, seat_name, model) or ""
    return [(key, mark) for key, mark in marks if key.scope != "plan" or key.partition == actual]


def candidates(cfg, band, scores, load=None, *, marked=None, recovery=False, allow_throttled=False, model_override=None):
    """(headroom score, model index, seat name, model entry) for every seat serving a model in the band.

    `load` counts live members per pool; each one docks its pool by spread_penalty so parallel spawns spread
    across seats rather than piling onto whichever seat a cached quota reading favors.
    """
    load = load or {}
    marked = blocks_for(cfg) if marked is None else marked
    out = []
    for model in cfg["models"]:
        if not band["min"] <= model["index"] <= band["max"]:
            continue
        for name in model["seats"]:
            seat_cfg = cfg["seats"].get(name)
            if not seat_cfg or (band.get("writes", True) and not writes(seat_cfg)):
                continue
            score = seat_score(cfg, scores, name)
            if score is None and not allow_throttled:
                continue
            marks = applicable_marks(cfg, name, model_override or model["model"], marked.get(name, ()))
            if bool(marks) != recovery or any(not mark.overdue() for _, mark in marks):
                continue
            if recovery:
                score = 0
            score -= cfg.get("spread_penalty", 0) * load.get(pool(cfg, name), 0)
            out.append((score, model["index"], name, model))
    return out


def role_band(cfg, role):
    band = cfg["roles"].get(role)
    if not band:
        raise SystemExit(f"swarm config: no band for role '{role}'; add roles.{role}: {{min, max}}")
    if not all(isinstance(band.get(k), (int, float)) for k in ("min", "max")):
        raise SystemExit(f"swarm config: roles.{role} needs numeric min and max, got {band!r}")
    return band


def rating_of(cfg, known, seat_name, entry):
    """The rating of a candidate, or None when it has no score or no cost per task."""
    try:
        model = resolve_model(cfg, seat_name, entry["model"])
    except SystemExit:
        model = entry["model"]
    rating = ratings.lookup(known, model, entry.get("effort"))
    return rating if rating and rating.task_usd else None


def cost_dock(cfg, rating, rated):
    """Points lost for being off the Pareto line: `pareto_weight` per doubling over the cheapest candidate that is as capable.

    A score within `pareto_margin` counts as as capable, so a few points cannot justify several times the cost."""
    floor = round(rating.index) - cfg.get("pareto_margin", 0)
    cheapest = min(other.task_usd for other in rated if round(other.index) >= floor)
    return cfg.get("pareto_weight", 0) * math.log2(rating.task_usd / cheapest)


def prefer_pareto(cfg, found):
    """Candidates with their headroom docked by how much dearer they are than an equal that could take the work now.

    An unrated candidate takes the largest dock, so that leaving a model out of the ratings cannot win it the pick."""
    known = ratings.load_or_warn() if len(found) > 1 else ratings.Ratings()
    by_candidate = [rating_of(cfg, known, c[2], c[3]) for c in found]
    rated = [rating for rating in by_candidate if rating]
    if not rated:
        return [(*c, float("-inf")) for c in found]
    docks = [cost_dock(cfg, rating, rated) if rating else None for rating in by_candidate]
    worst = max(dock for dock in docks if dock is not None)
    return [
        (score - (worst if dock is None else dock), index, name, model, -rating.task_usd if rating else float("-inf"))
        for (score, index, name, model), dock, rating in zip(found, docks, by_candidate)
    ]


def blocks_for(cfg):
    cache = {}
    result = {}
    for name in cfg["seats"]:
        marks = []
        for key in block_inventory(cfg, name):
            if key not in cache:
                cache[key] = blocks.read(key)
            if cache[key] is not None:
                marks.append((key, cache[key]))
        if marks:
            result[name] = marks
    return result


def choose(cfg, role, scores, load=None, *, model_override=None):
    """Pick by headroom among models in the role's band, strongly preferring the Pareto line of cost per task."""
    band = role_band(cfg, role)
    marked = blocks_for(cfg)
    options = {"marked": marked, "model_override": model_override}
    found = candidates(cfg, band, scores, load, **options)
    if not found:
        found = candidates(cfg, band, scores, load, recovery=True, **options)
    if not found:
        last = candidates(cfg, band, scores, load, recovery=True, allow_throttled=True, **options)
        if len({item[2] for item in last}) == 1:
            found = last
    if not found:
        message = f"swarm config: no unthrottled seat serves a model with index {band['min']}-{band['max']}"
        if marked:
            blocked = {key: mark for marks in marked.values() for key, mark in marks}
            names = ", ".join(f"{key.description}: {mark.reason}" for key, mark in blocked.items())
            message += f". Blocked: {names}"
        raise SystemExit(message)
    _, _, name, model, _ = max(prefer_pareto(cfg, found), key=lambda c: (c[0], c[1], c[4]))
    return {"harness": name, "model": model["model"], "effort": model.get("effort")}


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def codex_catalog():
    """Visible model slugs from the catalog Codex refreshes itself."""
    path = os.path.join(codex_home(), "models_cache.json")
    try:
        with open(path) as f:
            models = [m for m in json.load(f)["models"] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
        return [m["slug"] for m in models if m.get("visibility") != "hide"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"swarm config: cannot read the Codex model catalog {path}: {exc!r}; name a full model")


def resolve_model(cfg, seat_name, model):
    """Replace `*` in a Codex model with its newest version: `gpt-*-sol` becomes the highest numbered gpt-<n>-sol."""
    if not model or "*" not in model:
        return model
    if model.count("*") > 1:
        raise SystemExit(f"swarm config: model '{model}' has more than one '*'; it stands for the version only")
    kind = seat(cfg, seat_name)["kind"]
    if kind != "codex":
        raise SystemExit(f"swarm config: model '{model}' uses '*', which only codex seats resolve (seat '{seat_name}' is {kind})")
    pattern = re.compile(r"(\d+(?:\.\d+)*)".join(re.escape(part) for part in model.split("*")))
    matches = [(m.group(1), slug) for slug in codex_catalog() if (m := pattern.fullmatch(slug))]
    if not matches:
        raise SystemExit(f"swarm config: no model matches '{model}' in the Codex catalog")
    return max(matches, key=lambda found: [int(n) for n in found[0].split(".")])[1]


def band_model(cfg, role, seat_name):
    """The lowest-scored model in the role's band that a named seat serves, or {} to leave it to the harness."""
    band = cfg["roles"].get(role) or {}
    low, high = band.get("min"), band.get("max")
    if not all(isinstance(bound, (int, float)) for bound in (low, high)):
        return {}
    served = [m for m in cfg["models"] if seat_name in m["seats"] and low <= m["index"] <= high]
    return min(served, key=lambda m: m["index"], default={})


def probe_model(cfg, role, seat_name):
    band = cfg["roles"].get(role) or {}
    choices = [
        model for model in cfg["models"]
        if seat_name in model["seats"] and band.get("min", math.inf) <= model["index"] <= band.get("max", -math.inf)
    ]

    def price(entry):
        try:
            model = resolve_model(cfg, seat_name, entry["model"])
        except SystemExit:
            return math.inf, entry["index"]
        rate = rates.lookup(model, cfg["rates"])
        return (rates.agent_cost(rate) if rate is not None else math.inf, entry["index"])

    return min(choices, key=price, default={})


def seat(cfg, name):
    if name not in cfg["seats"]:
        raise SystemExit(
            f"swarm config: no seat '{name}' (have: {', '.join(sorted(cfg['seats']))}); edit {config_path()}"
        )
    return cfg["seats"][name]
