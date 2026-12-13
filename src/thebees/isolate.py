"""What a local claude or codex seat is given so that it reaches its own server and nothing else.

Both harnesses read many variables and files that name another provider or carry a real login. A local seat gets an
environment stripped of every variable in their families, a private config directory, a dummy key, and its endpoint
in flags and settings that outrank anything inherited. Measured on the real binaries: claude lets `--settings` env
beat the process environment and its own config files, and codex ignores OPENAI_BASE_URL but obeys `-c openai_base_url`."""
import json
import os
import re
from urllib.parse import unquote, urlsplit

from thebees.omp_providers import OMP_CLOUD_PROVIDERS, OMP_ENV

DUMMY_KEY = "sk-thebees-local-seat"
FAMILIES = ("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_", "CODEX_")
OMP_PREFIXES = ("AWS_", "AZURE_", "GOOGLE_", "GEMINI_", "FOUNDRY_")
BAD_ENDPOINT_CHARS = re.compile(r'[\s\x00-\x1f\x7f-\x9f"\\]')
VENDOR_SUFFIXES = (
    "anthropic.com", "claude.ai", "claude.com", "openai.com", "chatgpt.com", "amazonaws.com", "googleapis.com", "azure.com",
)
PROVIDER_SELECTORS = (
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_GATEWAY",
)
PROVIDER_URLS = (
    "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_AWS_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_GOOGLE_CLOUD_BASE_URL",
)
QUIET = ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_AUTOUPDATER", "DISABLE_ERROR_REPORTING")


def clean_env(env, kind=None):
    """`env` without the variables a harness reads to find another provider (or coordinator-only Queens vars).
    omp reads far more of them than the other two, so for it the list is the one omp ships (omp_providers.py)
    and the prefixes of the big clouds."""
    omp = kind == "omp"
    drop = FAMILIES + ("QUEENS_",) + (OMP_PREFIXES if omp else ())
    return {k: v for k, v in env.items() if not k.startswith(drop) and not (omp and k in OMP_ENV)}


def normalize_host(host):
    """A host as a URL parser sees it: percent-decoded, IDNA-mapped (full-width letters, ideographic dots), lower case, no
    trailing dot. Raises ValueError for a name that cannot be mapped."""
    host = unquote(host)
    if ":" in host:
        return host.lower()
    return host.encode("idna").decode("ascii").lower().rstrip(".")


def parse_endpoint(endpoint):
    """(endpoint without surrounding whitespace, its normalized host), or ValueError saying what is wrong."""
    text = endpoint.strip()
    if BAD_ENDPOINT_CHARS.search(text):
        raise ValueError("it holds whitespace, a control character, a quote or a backslash")
    try:
        parts = urlsplit(text)
        parts.port
        host = normalize_host(parts.hostname or "")
    except UnicodeError:
        raise ValueError("its host cannot be mapped to a DNS name") from None
    except ValueError as exc:
        raise ValueError(f"it is not a valid URL ({exc})") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("it must start with http:// or https://")
    if not host:
        raise ValueError("it names no host")
    return text, host


def endpoint_host(endpoint):
    return parse_endpoint(endpoint)[1]


def vendor_host(host):
    """The vendor suffix a normalized host falls under, or None."""
    return next((s for s in VENDOR_SUFFIXES if host == s or host.endswith("." + s)), None)


def exempt_from_proxy(env, host):
    """Add `host` to NO_PROXY and no_proxy, so an inherited proxy variable cannot take the seat's own traffic."""
    for name in ("NO_PROXY", "no_proxy"):
        listed = [word.strip() for word in env.get(name, "").split(",") if word.strip()]
        env[name] = ",".join(listed if host in listed else [*listed, host])


def refuse_terminator(words, where):
    if "--" in words:
        raise SystemExit(
            f"{where} contains '--', which ends option parsing, so the flags thebees adds after it, such as --model and "
            "--settings, would become prompt text. Remove it"
        )


def omp_model_problem(model):
    """Why `model` cannot be served by a local omp seat, or None."""
    provider, slash, rest = (model or "").partition("/")
    if not (slash and provider and rest) or any(c.isspace() for c in model):
        return "must be named <provider>/<model>, with both parts present and no spaces"
    if provider.lower() in OMP_CLOUD_PROVIDERS:
        return f"names {provider}, a cloud provider omp ships; a local seat serves only your own providers or ones omp runs here"
    return None


def claude_thebees_headers(room="", agent="", session_id=""):
    """Format `ANTHROPIC_CUSTOM_HEADERS` for local Claude seats so mlx-router attributes requests by room/member/session.

    Keep the `X-Swarm-*` wire header names until mlx-router recognizes and strips `X-Thebees-*`.
    """
    lines = []
    for name, raw in (
        ("X-Swarm-Room", room),
        ("X-Swarm-Member", agent),
        ("X-Session-Id", session_id),
    ):
        val = " ".join(str(raw or "").splitlines()).strip()
        if val:
            lines.append(f"{name}: {val}")
    return "\n".join(lines)


def claude_settings_env(endpoint, *, room="", agent="", session_id=""):
    env = {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": DUMMY_KEY, "ANTHROPIC_AUTH_TOKEN": ""}
    if headers := claude_thebees_headers(room=room, agent=agent, session_id=session_id):
        env["ANTHROPIC_CUSTOM_HEADERS"] = headers
    env.update({name: "0" for name in PROVIDER_SELECTORS})
    env.update({name: "" for name in PROVIDER_URLS})
    env.update({name: "1" for name in QUIET})
    return env


def claude_process_env(endpoint, *, room="", agent="", session_id=""):
    """The same endpoint, key and quiet switches in the process environment, for anything that reads it before settings."""
    env = {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": DUMMY_KEY, **{name: "1" for name in QUIET}}
    if headers := claude_thebees_headers(room=room, agent=agent, session_id=session_id):
        env["ANTHROPIC_CUSTOM_HEADERS"] = headers
    return env


def settings_value(flag, value, read_files=True):
    if value.lstrip().startswith("{"):
        text = value
    elif not read_files:
        return {}
    else:
        try:
            with open(value) as f:
                text = f.read()
        except OSError as exc:
            raise SystemExit(f"{flag} {value!r} cannot be read: {exc.strerror}")
    try:
        loaded = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"{flag} is not valid JSON: {exc}")
    if not isinstance(loaded, dict):
        raise SystemExit(f"{flag} must be a JSON object")
    return loaded


def split_settings(flags, read_files=True):
    """The flags without `--settings`, and the settings those flags carried, merged in order. A settings file is read from
    the working directory, as the worker does, and only when `read_files` is true."""
    rest, merged, i = [], {}, 0
    while i < len(flags):
        flag = flags[i]
        i += 1
        if flag != "--settings" and not flag.startswith("--settings="):
            rest.append(flag)
            continue
        if flag == "--settings":
            if i >= len(flags):
                raise SystemExit("--settings needs a value")
            value, i = flags[i], i + 1
        else:
            value = flag.partition("=")[2]
        merged = overlay(merged, settings_value("--settings", value, read_files))
    return rest, merged


def overlay(base, top):
    """`top` over `base`, key by key, with the `env` maps of both kept."""
    env = {**(base.get("env") or {}), **(top.get("env") or {})}
    return {**base, **top, **({"env": env} if env else {})}


def merge_settings(user, ours):
    """`ours` is the env thebees needs; it overrides the same names in the user's settings and keeps their other keys."""
    return overlay(user, {"env": ours})


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def claude_home(w):
    return private_dir(w.path(f"{w.key}.claude"))


def codex_home(w):
    return w.path(f"{w.key}.codex")


def prepare_codex_home(w):
    """A private CODEX_HOME holding an empty config and a dummy API-key login, so the real login is never read or sent."""
    home = private_dir(codex_home(w))
    with open(os.path.join(home, "config.toml"), "w"):
        pass
    auth = os.path.join(home, "auth.json")
    fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": DUMMY_KEY}, f)
    os.chmod(auth, 0o600)
    return home


def codex_flags(endpoint):
    """Global flags that go before `exec`: `-c` there outranks config files, and `-c openai_base_url` is the one
    setting that moves the OpenAI provider, which OPENAI_BASE_URL no longer does."""
    return [
        "-c", f'openai_base_url="{endpoint}"', "-c", 'model_provider="openai"', "-c", f'chatgpt_base_url="{endpoint}"',
        "-c", "analytics.enabled=false", "-c", 'otel.exporter="none"', "-c", 'otel.trace_exporter="none"',
        "-c", 'otel.metrics_exporter="none"', "--disable", "plugins",
    ]
