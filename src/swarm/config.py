"""Seat and model config for `swarm spawn` and `swarm worker`.

Reads $SWARM_CONFIG, else ~/.config/swarm/config.yaml (falling back to ~/.config/messagebus/swarm.yaml
if present). Without a file, built-in default seats apply.
"""
import json
import math
import os
import re
import shlex

import yaml

from swarm import rates, ratings

DEFAULT_CLAUDE_FLAGS = (
    "--permission-mode acceptEdits --allowedTools Edit Write Read Glob Grep "
    "Bash(git:*) Bash(gh:*) Bash(swarm:*) Bash(python:*) Bash(pytest:*) Bash(ls:*) "
    "Bash(cat:*) Bash(mkdir:*)"
)
KINDS = ("claude", "codex", "omp", "agy", "cmd")
LOCAL_KINDS = ("omp", "codex", "claude", "cmd")
METERS = ("claude", "codex", "agy")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HOURS_RE = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")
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


def check_seat(name, entry):
    if entry.get("kind") not in KINDS:
        raise SystemExit(f"swarm config: seat '{name}' has kind {entry.get('kind')!r}; use one of {KINDS}")
    check_meter(name, entry)
    launcher = entry.get("launcher")
    if launcher is not None and not (isinstance(launcher, list) and launcher and all(isinstance(a, str) for a in launcher)):
        raise SystemExit(f"swarm config: seats.{name}.launcher must be a non-empty list of strings, got {launcher!r}")
    if not is_local(entry):
        return
    if entry["local"] is not True:
        raise SystemExit(f"swarm config: seats.{name}.local must be true or false, got {entry['local']!r}")
    if entry["kind"] not in LOCAL_KINDS:
        raise SystemExit(f"swarm config: seats.{name} is a {entry['kind']} seat; local seats are one of {LOCAL_KINDS}")
    probe = entry.get("probe")
    if probe is not None and not (isinstance(probe, str) and probe.startswith(("http://", "https://"))):
        raise SystemExit(f"swarm config: seats.{name}.probe must be an http or https URL, got {probe!r}")
    capacity = entry.get("capacity", 1)
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
        raise SystemExit(f"swarm config: seats.{name}.capacity must be a whole number of at least 1, got {capacity!r}")


def check_meter(name, entry):
    meter = entry.get("meter")
    if meter is not None and not valid_meter(meter):
        raise SystemExit(
            f"swarm config: seats.{name}.meter must be one of {METERS}, {{command: [...]}} or {{agy: POOL}}, got {meter!r}"
        )
    weight = entry.get("weight", 1)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
        raise SystemExit(f"swarm config: seats.{name}.weight must be a number above 0, got {weight!r}")
    account = entry.get("account", "x")
    if not (isinstance(account, str) and re.fullmatch(r"[A-Za-z0-9._-]+", account)):
        raise SystemExit(f"swarm config: seats.{name}.account must be a name of letters, digits, dots, underscores and hyphens, got {account!r}")


def valid_meter(meter):
    if isinstance(meter, str):
        return meter in METERS
    if not isinstance(meter, dict) or len(meter) != 1:
        return False
    (key, value), = meter.items()
    if key == "command":
        return isinstance(value, list) and bool(value) and all(isinstance(part, str) for part in value)
    return key == "agy" and isinstance(value, str)


def parse_headroom(raw):
    """The `headroom:` section: the usual daily pace and the free percent under which a window throttles."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SystemExit(f"swarm config: headroom must be a mapping, got {raw!r}")
    out = {}
    for key, low, high in (("daily_pct", 0, 100), ("floor_pct", 0, 100)):
        value = raw.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise SystemExit(f"swarm config: headroom.{key} must be a number from {low} to {high}, got {value!r}")
        out[key] = float(value)
    return out


ENV_OPTIONS_WITH_VALUE = ("-u", "--unset", "-C", "--chdir")
ENDPOINT_VARS = {"claude": "ANTHROPIC_BASE_URL", "codex": "OPENAI_BASE_URL"}


def launcher_words(launcher):
    """A launcher's words, with any word that holds spaces split shell-style, so `env -S "a b"` and `sh -c "a b"` show
    a and b. `--split-string=a` and `-Sa` are read as the word a."""
    words = []
    for word in launcher:
        if word.startswith("--split-string="):
            word = word[len("--split-string="):]
        elif word.startswith("-S") and len(word) > 2:
            word = word[2:]
        try:
            words += shlex.split(word) if any(c.isspace() for c in word) else [word]
        except ValueError:
            words.append(word)
    return words


def parse_launcher(launcher):
    """(VAR=value words, binary, arguments) of a launcher: its first word after `env`, its options and assignments."""
    words, assignments, i = launcher_words(launcher), [], 0
    if words and os.path.basename(words[0]) == "env":
        i = 1
        while i < len(words) and (words[i].startswith("-") or "=" in words[i]):
            if not words[i].startswith("-"):
                assignments.append(words[i])
            i += 2 if words[i] in ENV_OPTIONS_WITH_VALUE else 1
    return assignments, (words[i] if i < len(words) else None), words[i + 1:]


def endpoint_set(endpoint, words):
    """Whether the launcher's words, applied in order the way `env` applies them, leave `endpoint` set to something.

    `VAR=` empties it and `-u VAR`, `--unset VAR` or `--unset=VAR` removes it, so a later one cancels an earlier value."""
    pointed = False
    for i, word in enumerate(words):
        if word.startswith(endpoint + "="):
            pointed = bool(word[len(endpoint) + 1:])
        elif word in ("-u", "--unset") and words[i + 1:i + 2] == [endpoint] or word == f"--unset={endpoint}":
            pointed = False
    return pointed


def reaches_cloud(kind, launcher):
    """Whether a launcher can still run the harness's own cloud binary.

    A word that is the binary's name, wherever it sits (behind env, nohup, nice, sh -c and the like), needs something that
    points it elsewhere: for claude an ANTHROPIC_BASE_URL assignment, for codex an OPENAI_BASE_URL assignment or an
    argument after it, for omp an argument after it. An empty assignment or a later unset does not count. A wrapper
    script with another name is the user's word."""
    if not launcher:
        return True
    words = launcher_words(launcher)
    endpoint = ENDPOINT_VARS.get(kind)
    pointed = bool(endpoint) and endpoint_set(endpoint, words)
    for i, word in enumerate(words):
        if os.path.basename(word) == kind and not pointed and (kind == "claude" or not words[i + 1:]):
            return True
    return False


def check_launchers(seats, models):
    """A local seat must not be able to run the cloud harness: its launcher (or an omp model prefix) names the endpoint."""
    for name, entry in seats.items():
        kind = entry["kind"]
        if not (is_local(entry) and kind in ("claude", "codex", "omp") and reaches_cloud(kind, entry.get("launcher"))):
            continue
        if kind != "omp":
            hint = f"{ENDPOINT_VARS[kind]}=..." if kind in ENDPOINT_VARS else "SOME_BASE_URL=..."
            raise SystemExit(
                f"swarm config: seats.{name} is a local {kind} seat whose launcher still reaches the cloud {kind}; "
                f"set seats.{name}.launcher to a command that points it at your endpoint, such as [env, {hint}, {kind}]"
            )
        served = [m["model"] for m in models if name in (m.get("seats") or [])]
        if not served or not all("/" in model for model in served):
            raise SystemExit(
                f"swarm config: seats.{name} is a local omp seat whose launcher still reaches the cloud omp, so it needs "
                f"models named <provider>/<model> from a local provider (found {served or 'none'}); or set "
                f"seats.{name}.launcher to an omp profile with local providers only"
            )


def check_pools(seats):
    sizes = {}
    for name, entry in seats.items():
        if not is_local(entry):
            continue
        pool_name, size = entry.get("pool", name), entry.get("capacity", 1)
        if sizes.setdefault(pool_name, size) != size:
            raise SystemExit(f"swarm config: seats in pool {pool_name} disagree on capacity ({sizes[pool_name]} and {size})")


def minutes_of(text, key):
    match = HOURS_RE.fullmatch(text.strip()) if isinstance(text, str) else None
    if not match:
        raise SystemExit(f"swarm config: {key} entry {text!r} must look like '18:00-09:00'")
    start_h, start_m, end_h, end_m = map(int, match.groups())
    if max(start_h, end_h) > 23 or max(start_m, end_m) > 59 or (start_h, start_m) == (end_h, end_m):
        raise SystemExit(f"swarm config: {key} entry {text!r} needs real times and different start and end")
    return start_h * 60 + start_m, end_h * 60 + end_m


def parse_local(raw):
    """The `local:` section: which roles may use local seats by default, and when."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SystemExit(f"swarm config: local must be a mapping, got {raw!r}")
    roles, hours, days, below = (raw.get(k) for k in ("roles", "hours", "days", "below"))
    for key, value in (("roles", roles), ("hours", hours), ("days", days)):
        if value is not None and not isinstance(value, list):
            raise SystemExit(f"swarm config: local.{key} must be a list, got {value!r}")
    if below is not None and (isinstance(below, bool) or not isinstance(below, (int, float))):
        raise SystemExit(f"swarm config: local.below must be a number, got {below!r}")
    unknown = [d for d in days or [] if not isinstance(d, str) or d.lower() not in DAYS]
    if unknown:
        raise SystemExit(f"swarm config: local.days has {unknown!r}; use {', '.join(DAYS)}")
    return {
        "roles": [str(role) for role in roles or []],
        "hours": [minutes_of(text, "local.hours") for text in hours or []],
        "days": frozenset(DAYS.index(d.lower()) for d in days or []),
        "below": None if below is None else float(below),
    }


def load(path=None):
    raw = read_file(path or config_path())
    seats = dict(raw.get("seats") or DEFAULT_SEATS)
    seats.setdefault("cmd", DEFAULT_SEATS["cmd"])
    for name, entry in seats.items():
        check_seat(name, entry)
    check_pools(seats)
    check_launchers(seats, raw.get("models") or [])
    return {
        "seats": seats,
        "picker": raw.get("picker"),
        "models": raw.get("models") or [],
        "roles": raw.get("roles") or {},
        "local": parse_local(raw.get("local")),
        "headroom": parse_headroom({} if "headroom" in raw and raw["headroom"] is None else raw.get("headroom")),
        "rates": rates.parse(raw.get("rates") or {}),
        "ratings_key_command": key_command(raw.get("ratings_key_command")),
        "unknown_score": float(raw.get("unknown_score", 0)),
        "spread_penalty": float(raw.get("spread_penalty", 10)),
        "pareto_weight": non_negative(raw, "pareto_weight", 30),
        "pareto_margin": non_negative(raw, "pareto_margin", 5),
        "claude_flags": shlex.split(raw.get("claude_flags") or DEFAULT_CLAUDE_FLAGS),
    }


def non_negative(raw, key, default):
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise SystemExit(f"swarm config: {key} must be a finite number of at least 0, got {value!r}")
    return float(value)


def is_local(seat_cfg):
    return "local" in seat_cfg and seat_cfg["local"] is not False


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


def candidates(cfg, band, scores, load=None):
    """(headroom score, model index, seat name, model entry) for every cloud seat serving a model in the band.

    `load` counts live members per pool; each one docks its pool by spread_penalty so parallel spawns spread
    across seats rather than piling onto whichever seat a cached quota reading favors.
    """
    load = load or {}
    out = []
    for model in cfg["models"]:
        if not band["min"] <= model["index"] <= band["max"]:
            continue
        for name in model["seats"]:
            seat_cfg = cfg["seats"].get(name)
            if not seat_cfg or is_local(seat_cfg):
                continue
            score = seat_score(cfg, scores, name)
            if score is None or (band.get("writes", True) and not writes(seat_cfg)):
                continue
            score -= cfg.get("spread_penalty", 0) * load.get(pool(cfg, name), 0)
            out.append((score, model["index"], name, model))
    return out


def local_candidates(cfg, band, local_scores, model=None):
    """Like `candidates` for local seats: the band minimum is waived and a seat's own free-slot score is used.

    `local_scores` holds a score per local seat that is up and has a free slot; others are not candidates."""
    out = []
    for entry in cfg["models"]:
        if entry["index"] > band["max"] or (model and not model_matches(entry["model"], model)):
            continue
        for name in entry["seats"]:
            seat_cfg = cfg["seats"].get(name)
            score = local_scores.get(name)
            if not seat_cfg or not is_local(seat_cfg) or score is None:
                continue
            if band.get("writes", True) and not writes(seat_cfg):
                continue
            out.append((score, entry["index"], name, entry))
    return out


def role_band(cfg, role):
    band = cfg["roles"].get(role)
    if not band:
        raise SystemExit(f"swarm config: no band for role '{role}'; add roles.{role}: {{min, max}}")
    if not all(isinstance(band.get(k), (int, float)) for k in ("min", "max")):
        raise SystemExit(f"swarm config: roles.{role} needs numeric min and max, got {band!r}")
    return band


PRICE_FLOOR = 0.001  # USD per task: below it a price is rounding, and a task that costs nothing is the cheapest


def rating_of(cfg, known, seat_name, entry):
    """The rating of a candidate, or None when it has no score or no cost per task. A cost of 0 is a real, cheapest cost."""
    try:
        model = resolve_model(cfg, seat_name, entry["model"])
    except SystemExit:
        model = entry["model"]
    rating = ratings.lookup(known, model, entry.get("effort"))
    return rating if rating and rating.task_usd is not None else None


def cost_dock(cfg, rating, rated):
    """Points lost for being off the Pareto line: `pareto_weight` per doubling over the cheapest candidate that is as capable.

    A score within `pareto_margin` counts as as capable, so a few points cannot justify several times the cost."""
    floor = round(rating.index) - cfg.get("pareto_margin", 0)
    cheapest = max(min(other.task_usd for other in rated if round(other.index) >= floor), PRICE_FLOOR)
    return cfg.get("pareto_weight", 0) * math.log2(max(rating.task_usd, PRICE_FLOOR) / cheapest)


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


def best(found):
    """The candidate with the most headroom, then the highest index, then the lowest cost per task."""
    _, _, name, model, _ = max(found, key=lambda c: (c[0], c[1], c[4]))
    return {"harness": name, "model": model["model"], "effort": model.get("effort")}


def choose(cfg, role, scores, load=None, local_scores=None, local_below=None, local_model=None):
    """Pick by headroom among models in the role's band, strongly preferring the Pareto line of cost per task.

    Cloud candidates are docked for cost. Local seats join undocked when `local_scores` is given, and with `local_below`
    only when no cloud seat's undocked headroom is above it."""
    band = role_band(cfg, role)
    found = candidates(cfg, band, scores, load)
    docked = prefer_pareto(cfg, found)
    if local_scores and (local_below is None or max((c[0] for c in found), default=local_below) <= local_below):
        docked += [(*c, 0.0) for c in local_candidates(cfg, band, local_scores, local_model)]
    if not docked:
        raise SystemExit(f"swarm config: no unthrottled seat serves a model with index {band['min']}-{band['max']}")
    return best(docked)


def choose_local(cfg, role, local_scores, model=None):
    """The best local seat for the role, or None when none is up with a free slot."""
    found = [(*c, 0.0) for c in local_candidates(cfg, role_band(cfg, role), local_scores, model)]
    return best(found) if found else None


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


def version_pattern(model):
    return re.compile(r"(\d+(?:\.\d+)*)".join(re.escape(part) for part in model.split("*")))


def model_matches(listed, model):
    """Whether `model` is the config's `listed` model, or the version its `*` stands for."""
    return listed == model or bool(model and "*" in listed and version_pattern(listed).fullmatch(model))


def resolve_model(cfg, seat_name, model):
    """Replace `*` in a Codex model with its newest version: `gpt-*-sol` becomes the highest numbered gpt-<n>-sol."""
    if not model or "*" not in model:
        return model
    if model.count("*") > 1:
        raise SystemExit(f"swarm config: model '{model}' has more than one '*'; it stands for the version only")
    kind = seat(cfg, seat_name)["kind"]
    if kind != "codex":
        raise SystemExit(f"swarm config: model '{model}' uses '*', which only codex seats resolve (seat '{seat_name}' is {kind})")
    pattern = version_pattern(model)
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


def seat(cfg, name):
    if name not in cfg["seats"]:
        raise SystemExit(
            f"swarm config: no seat '{name}' (have: {', '.join(sorted(cfg['seats']))}); edit {config_path()}"
        )
    return cfg["seats"][name]
