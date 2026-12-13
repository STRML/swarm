"""Fill the private ratings file from the Artificial Analysis API with the user's own key."""
import datetime
import http.client
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request

from thebees import ratings

URL = "https://artificialanalysis.ai/api/v2/language/models/free"
ATTRIBUTION = "Artificial Analysis, https://artificialanalysis.ai/"
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
MAX_PAGES = 20
TIMEOUT = 30
KEY = re.compile(r"[!-~]+")
LABEL = re.compile(r"\(([^()]*)\)\s*$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


def api_key(command):
    key = os.environ.get("AA_API_KEY", "").strip() or (run_key_command(command) if command else "")
    if not key:
        raise SystemExit("thebees ratings: set AA_API_KEY, or ratings_key_command in the config (see docs/seats.md)")
    if not KEY.fullmatch(key):
        raise SystemExit("thebees ratings: the key is not a single word; check AA_API_KEY or what ratings_key_command prints")
    return key


def run_key_command(command):
    try:
        out = subprocess.run(command, capture_output=True, text=True, check=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"thebees ratings: ratings_key_command failed: {type(exc).__name__}")
    return out.stdout.strip()


def get_page(url, key, page):
    request = urllib.request.Request(f"{url}?page={page}", headers={"x-api-key": key, "User-Agent": "thebees-ratings"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        reason = {401: "the key was refused", 403: "this key's plan does not cover it", 429: "the daily limit is used up"}
        raise SystemExit(f"thebees ratings: HTTP {exc.code}: {reason.get(exc.code, exc.reason)}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SystemExit(f"thebees ratings: cannot read {url}: {type(exc).__name__}")  # its text can quote the request headers
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise SystemExit(f"thebees ratings: {url} answered in a shape this version does not know")
    return body


def pages(url, key):
    for page in range(1, MAX_PAGES + 1):
        body = get_page(url, key, page)
        yield body
        if not dig(body, "pagination", "has_more"):
            return
    raise SystemExit(f"thebees ratings: the API has more than {MAX_PAGES} pages; the file was left alone")


def effort_of(name):
    """The effort in a display name such as `Some Model (High, Default Fallback)`, or None."""
    label = LABEL.search(name if isinstance(name, str) else "")
    word = label.group(1).split(",")[0].strip().lower() if label else ""
    return word if word in EFFORTS else None


def dig(value, *keys):
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def read_row(row):
    """(model, effort, entry) of one API row, or None when it has no score at a known effort."""
    if not isinstance(row, dict):
        return None
    effort = effort_of(row.get("name"))
    index = dig(row, "evaluations", "artificial_analysis_intelligence_index")
    if not effort or not isinstance(row.get("slug"), str) or not ratings.number(index):
        return None
    entry = {"index": index}
    cost = dig(row, "artificial_analysis_intelligence_index_cost", "cost_per_task", "total_cost")
    if ratings.number(cost):
        entry["task_usd"] = cost
    return row["slug"].removesuffix(f"-{effort}"), effort, entry


def collect(url, key):
    """({model: {effort: entry}}, index version)"""
    models, version = {}, ""
    for body in pages(url, key):
        version = body.get("intelligence_index_version", version)
        for model, effort, entry in filter(None, map(read_row, body["data"])):
            models.setdefault(model, {}).setdefault(effort, entry)
    if not models:
        raise SystemExit("thebees ratings: the API returned no scores; the file was left alone")
    return models, version


class _PrimaryExistsError(OSError):
    """Raised only when atomic exclusive publication detects that the target file appeared concurrently."""


def save(path, data, *, exclusive=False):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=folder, prefix=".ratings-", suffix=".json")  # mkstemp makes it 0600
    published = False
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
            f.write("\n")
        if exclusive:
            try:
                os.link(temp, path)
            except FileExistsError as exc:
                raise _PrimaryExistsError(exc.errno, exc.strerror, path) from exc
            published = True
            try:
                os.unlink(temp)
            except OSError:
                pass
        else:
            os.replace(temp, path)
            published = True
    except OSError:
        if not published:
            try:
                os.unlink(temp)
            except OSError:
                pass
        raise


def kept_models(path, fetched):
    """Models the user added by hand. A fetched model replaces its whole entry, under any spelling."""
    names = {ratings.normal(model) for model in fetched}
    return {m: efforts for m, efforts in ratings.read(path).get("models", {}).items() if ratings.normal(m) not in names}


def run(cfg):
    key = api_key(cfg["ratings_key_command"])
    source_path = ratings.default_path()
    target_path = ratings.write_path()
    ratings.load(source_path)  # refuse to replace a file that is broken
    models, version = collect(os.environ.get("THEBEES_RATINGS_URL") or URL, key)
    data = {
        "source": f"Artificial Analysis Intelligence Index v{version} (https://artificialanalysis.ai/), for your own use",
        "as_of": datetime.date.today().isoformat(),
        "models": {**kept_models(source_path, models), **models},
    }
    try:
        if source_path != target_path:
            save(target_path, data, exclusive=True)
        else:
            save(target_path, data)
    except _PrimaryExistsError:
        raise SystemExit(
            f"thebees ratings: {target_path} appeared during fetch; re-run to update it without overwriting concurrent edits"
        )
    except OSError as exc:
        raise SystemExit(f"thebees ratings: cannot write {target_path}: {exc.strerror}")
    print(f"wrote {sum(map(len, models.values()))} ratings of {len(models)} models to {target_path}")
    print(f"Data: {ATTRIBUTION}. For your own use: its terms restrict redistribution, so don't commit or publish the file.")
    return 0
