"""What a local claude or codex seat is given so that it reaches its own server and nothing else.

Both harnesses read many variables and files that name another provider or carry a real login. A local seat gets an
environment stripped of every variable in their families, a private config directory, a dummy key, and its endpoint
in flags and settings that outrank anything inherited. Measured on the real binaries: claude lets `--settings` env
beat the process environment and its own config files, and codex ignores OPENAI_BASE_URL but obeys `-c openai_base_url`."""
import json
import os
from urllib.parse import urlsplit

DUMMY_KEY = "sk-swarm-local-seat"
FAMILIES = ("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_", "CODEX_")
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


def clean_env(env):
    return {k: v for k, v in env.items() if not k.startswith(FAMILIES)}


def vendor_host(endpoint):
    """The vendor host an endpoint names, or None."""
    host = (urlsplit(endpoint).hostname or "").rstrip(".").lower()
    return next((s for s in VENDOR_SUFFIXES if host == s or host.endswith("." + s)), None)


def claude_settings_env(endpoint):
    env = {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": DUMMY_KEY, "ANTHROPIC_AUTH_TOKEN": ""}
    env.update({name: "0" for name in PROVIDER_SELECTORS})
    env.update({name: "" for name in PROVIDER_URLS})
    env.update({name: "1" for name in QUIET})
    return env


def claude_process_env(endpoint):
    """The same endpoint, key and quiet switches in the process environment, for anything that reads it before settings."""
    return {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": DUMMY_KEY, **{name: "1" for name in QUIET}}


def settings_value(flag, value):
    if value.lstrip().startswith("{"):
        text = value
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


def split_settings(flags):
    """The flags without `--settings`, and the settings those flags carried, merged in order."""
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
        merged = overlay(merged, settings_value("--settings", value))
    return rest, merged


def overlay(base, top):
    """`top` over `base`, key by key, with the `env` maps of both kept."""
    env = {**(base.get("env") or {}), **(top.get("env") or {})}
    return {**base, **top, **({"env": env} if env else {})}


def merge_settings(user, ours):
    """`ours` is the env swarm needs; it overrides the same names in the user's settings and keeps their other keys."""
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
        "--disable", "plugins",
    ]
