"""Read-only follow-up to reuse_feasibility.py (version 4): how consistent
are the existing 120B categories that waiting events could reuse?

reuse_agreement.py, version 4 (2026-12-03). Everything above section 4 is
version 4 of reuse_feasibility.py unchanged (the same validity checks,
memory safeguards, filters and digest), except that labels with no stored
model name are counted separately for information and are never eligible.
Only the analysis differs: for K2 and K3 it splits waiting events into
groups whose eligible labels all agree, groups whose labels disagree,
unlabeled groups repeated inside the queue, and singletons.

Changed in version 2: a final queue consistency check. All K2 and K3
aggregation is finished before anything from the analysis is printed. The
script then reads /health/ready once more and prints the analysis only if
the waiting count still equals the original count; otherwise it stops and
says the queue changed during the measurement. The run instructions below
now name this file.

Changed in version 3: manual mode no longer takes the readings as startup
arguments (--waiting-before and --waiting-after are gone; passing them is an
error). With --manual-health the script asks you to type each
/health/ready reading at the moment it is needed: just before its own
count, immediately after its own count, and after all K2 and K3
aggregation. An empty, non-numeric or missing answer stops the run.

Changed in version 4: a typed reading is accepted only if it is 1 to 9
ASCII digits (0-9) after trimming spaces. Signs, separators, Unicode digits
(such as full-width or superscript digits), longer answers and undecodable
input are rejected without a traceback, and the run stops as for any other
invalid reading.

Original header of version 4 follows.

Category reuse only. Keep/hide decisions are not
analysed for reuse: the database does not store the model's own keep/hide
answer separately from other systems that deactivate events.

HOW TO RUN (Render Shell, Dashboard > Bulletin > Shell)
    cat > /tmp/reuse_agreement.py      # paste this file, then Ctrl-D
    python /tmp/reuse_agreement.py

The script reads /health/ready itself (one GET to the public site) just
before and just after its own count, and continues only if all three
numbers are equal, then reads it a final time after all aggregation. If
that fetch fails, it stops. To enter the readings by hand instead, run
    python /tmp/reuse_agreement.py --manual-health
and, each time it asks, open /health/ready in a browser and type the
current ai_categorization.waiting value (three prompts in all).
Avoid running it within a few minutes of 00:00 UTC (the queue's "today"
changes at midnight). Labeling sends one batch about every 30 minutes, so a
run that straddles one stops with "queue changed"; just run it again.

Note: equal counts before, during and after are a consistency check on the
number of waiting events, not proof that the same events were waiting. The
script's reads are not one transactional snapshot of every event (events
can be added, labeled or removed in equal numbers between readings).

SAFETY
* Opens /data/app.db with SQLite's read-only URI mode (mode=ro) plus
  PRAGMA query_only=ON, and checks that writes are refused before reading
  anything. No row, label, visibility, schema or setting can change.
* No Groq calls. No app import (standard library only).
* Container memory: Render's 512 MB limit covers the whole container, app
  included, and the app has peaked near 413 MB. The script reads the
  container's cgroup memory (v2 memory.current/memory.max/memory.stat, or v1
  equivalents) and uses the working set: usage minus inactive file cache,
  which the kernel reclaims before it would kill anything. It refuses to
  start unless the working set is at most 360 MB, and stops itself the moment
  the working set passes 472 MB (40 MB under the limit) or its own memory
  passes 40 MB. 413 MB of app plus 40 MB of script is 453 MB, under the stop
  line. It checks every 25 rows and during every summary step. If it cannot
  read the cgroup values or its own memory it refuses to run (fails closed).
* Streams every query through its cursor. Per text group it keeps only
  counts, category ids, start slots of waiting events, the earliest
  created_at and one short title. SQLite's page cache is capped at 2 MB,
  temp storage goes to disk, memory-mapping is off, no query sorts and the
  summaries are built incrementally (no sorted copies of the groups).

WHAT IS COPIED FROM PRODUCTION CODE (main, 4517a1f)
* Waiting filter: the SQL that SQLAlchemy compiles for
  app.services.ai_categorization.pending_events on SQLite.
* Category-relevant content: app.services.ai_categorizer._clean and
  _event_payload. The title is cut to 200 characters, source category to
  100, venue to 120 and description to 600 (AI_DESCRIPTION_CHARS), each
  after collapsing whitespace, with an ellipsis character (U+2026) added
  when cut. The experimental digest covers those four fields exactly as the
  model receives them, but intentionally excludes the unique event id that
  _event_payload also sends. "Identical" below therefore means identical
  category-relevant content excluding unique event ids, not an identical
  model payload. The script checks that the running service's effective
  AI_DESCRIPTION_CHARS is 600 and stops otherwise. The digest is separate
  from the production ai_input_hash (app.services.ai_label_state), which the
  script only recomputes to check that a label's words are unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import struct
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta

DB_PATH = os.environ.get("REUSE_DB_PATH", "/data/app.db")
HEALTH_URL = os.environ.get(
    "REUSE_HEALTH_URL", "https://city-events-ryjd.onrender.com/health/ready"
)
SOURCE_FILE = os.environ.get(
    "REUSE_SOURCE_FILE", "/srv/backend/app/services/ai_categorizer.py"
)
CONFIG_FILE = os.environ.get("REUSE_CONFIG_FILE", "/srv/backend/app/config.py")
DOTENV_FILE = os.environ.get("REUSE_DOTENV_FILE", "/srv/backend/.env")
EXPECTED_PROMPT_VERSION = "cat-v3"
MAIN_MODEL = "openai/gpt-oss-120b"
DESCRIPTION_CHARS = 600
TITLE_KEEP = 60

MB = 1024 * 1024
PLAN_LIMIT_MB = 512  # Render plan; used if the cgroup reports no lower limit
START_MAX_MB = 360  # refuse to start above this container working set
STOP_MARGIN_MB = 40  # stop when the working set is this close to the limit
SCRIPT_MAX_MB = 40  # the script's own resident memory
CHECK_EVERY = 25  # rows between memory checks
MAX_ANSWER_DIGITS = 9  # a typed /health/ready reading: 0 to 999,999,999
ASCII_DIGITS = frozenset("0123456789")

parser = argparse.ArgumentParser()
parser.add_argument(
    "--manual-health", action="store_true",
    help="type each /health/ready waiting reading when asked instead of fetching it",
)
args = parser.parse_args()


def stop(message: str) -> None:
    print(f"\nSTOPPED: {message}")
    print("No analysis is shown, because its numbers would not be trustworthy or the run")
    print("was not safe to continue. Nothing was changed.")
    sys.exit(2)


# --- Memory ------------------------------------------------------------------


def _read(path: str) -> str | None:
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def _stat_value(text: str | None, *names: str) -> int:
    for line in (text or "").splitlines():
        key, _, value = line.partition(" ")
        if key in names:
            return int(value)
    return 0


def container_memory() -> tuple[float, float, float] | None:
    """(usage MB, working set MB, limit MB) for this container, or None."""
    current = _read("/sys/fs/cgroup/memory.current")  # cgroup v2
    if current is not None:
        limit = _read("/sys/fs/cgroup/memory.max")
        inactive = _stat_value(_read("/sys/fs/cgroup/memory.stat"), "inactive_file")
    else:  # cgroup v1
        current = _read("/sys/fs/cgroup/memory/memory.usage_in_bytes")
        limit = _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        inactive = _stat_value(
            _read("/sys/fs/cgroup/memory/memory.stat"), "total_inactive_file", "inactive_file"
        )
    if current is None or not current.isdigit():
        return None
    usage = int(current) / MB
    limit_mb = PLAN_LIMIT_MB
    if limit and limit.isdigit():
        limit_mb = min(int(limit) / MB, PLAN_LIMIT_MB)
    return usage, max(usage - inactive / MB, 0.0), limit_mb


def own_rss_mb() -> float | None:
    """This process's resident memory in MB, or None if it cannot be read."""
    for line in (_read("/proc/self/status") or "").splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1]) / 1024
            except (IndexError, ValueError):
                return None
    return None


peak = {"working": 0.0, "own": 0.0}


def check_memory() -> None:
    reading = container_memory()
    if reading is None:
        stop("container memory can no longer be read.")
    _usage, working, limit = reading
    own = own_rss_mb()
    if own is None:
        stop("this script's own memory (VmRSS in /proc/self/status) cannot be read.")
    peak["working"] = max(peak["working"], working)
    peak["own"] = max(peak["own"], own)
    if working > limit - STOP_MARGIN_MB:
        stop(f"container working set reached {working:.0f} MB of {limit:.0f} MB; stopping "
             "to leave the application its headroom.")
    if own > SCRIPT_MAX_MB:
        stop(f"this script's memory reached {own:.0f} MB (limit {SCRIPT_MAX_MB} MB).")


class Rows:
    """Counts rows and checks memory every CHECK_EVERY rows."""

    n = 0

    @classmethod
    def tick(cls) -> None:
        cls.n += 1
        if cls.n % CHECK_EVERY == 0:
            check_memory()


# --- 1. Validity and safety checks -------------------------------------------

start = container_memory()
if start is None:
    stop("cannot read the container's cgroup memory, so the headroom cannot be checked.")
usage0, working0, limit0 = start
print(f"Container memory at start: working set {working0:.0f} MB (usage {usage0:.0f} MB "
      f"incl. reclaimable cache), limit {limit0:.0f} MB; stop line "
      f"{limit0 - STOP_MARGIN_MB:.0f} MB")
if working0 > START_MAX_MB:
    stop(f"container working set is {working0:.0f} MB, above the {START_MAX_MB} MB start "
         "limit; not enough headroom. Try again when the app is quieter.")
if limit0 - STOP_MARGIN_MB - working0 < SCRIPT_MAX_MB:
    stop("not enough memory headroom below the stop line for this script.")
check_memory()  # also fails closed if the script's own memory cannot be read

if not os.path.isfile(DB_PATH) or os.path.getsize(DB_PATH) == 0:
    stop(f"database file {DB_PATH} does not exist or is empty.")

con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
con.execute("PRAGMA query_only = ON")
con.execute("PRAGMA cache_size = -2000")  # 2 MB page cache
con.execute("PRAGMA temp_store = 1")  # temp data on disk, not in memory
con.execute("PRAGMA mmap_size = 0")

if con.execute("PRAGMA query_only").fetchone()[0] != 1:
    stop("PRAGMA query_only did not take effect.")
try:
    con.execute("CREATE TEMP TABLE _reuse_write_probe (x INTEGER)")
except sqlite3.Error:
    pass  # expected: writes are refused
else:
    stop("a write was accepted; the connection is not read-only.")
try:
    con.execute("BEGIN IMMEDIATE")
except sqlite3.Error:
    pass  # expected: the file is opened read-only
else:
    con.rollback()
    stop("a write transaction was accepted; the file is not read-only.")

columns = {row[1] for row in con.execute("PRAGMA table_info(events)")}
needed = {
    "id", "title", "description", "source_category", "venue", "city_id", "website_id",
    "start_date", "start_time", "end_date", "created_at", "is_active", "is_cancelled",
    "archived_at", "is_recurrence_parent", "duplicate_status", "category_id",
    "category_source", "category_override_id", "ai_prompt_version", "ai_label_status",
    "ai_input_hash", "ai_model",
}
missing = needed - columns
if missing:
    stop(f"events table lacks columns {sorted(missing)}; the schema is not what this "
         "script was written for.")

prompt_version = None
source_text = _read(SOURCE_FILE)
if source_text:
    match = re.search(r'^PROMPT_VERSION\s*=\s*"([^"]+)"', source_text, re.M)
    prompt_version = match.group(1) if match else None
del source_text
if prompt_version is None:
    stop(f"could not read PROMPT_VERSION from {SOURCE_FILE}.")
if prompt_version != EXPECTED_PROMPT_VERSION:
    stop(f"the running code's PROMPT_VERSION is {prompt_version!r}, not "
         f"{EXPECTED_PROMPT_VERSION!r}.")



def effective_description_chars() -> tuple[int | None, str]:
    """AI_DESCRIPTION_CHARS as the running service sees it: the environment
    variable (pydantic settings match names case-insensitively), else the
    .env file, else the default in app/config.py."""
    for key, value in os.environ.items():
        if key.upper() == "AI_DESCRIPTION_CHARS":
            return (int(value) if value.strip().isdigit() else None), "environment"
    for line in (_read(DOTENV_FILE) or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().upper() == "AI_DESCRIPTION_CHARS":
            value = value.strip().strip("'\"")
            return (int(value) if value.isdigit() else None), DOTENV_FILE
    match = re.search(r"^\s*ai_description_chars\s*:\s*int\s*=\s*(\d+)",
                      _read(CONFIG_FILE) or "", re.M)
    return (int(match.group(1)) if match else None), f"default in {CONFIG_FILE}"


# The Render Shell must see the service's own environment, or the setting
# above could be missed. GROQ_API_KEY is always set on the service; only its
# presence is checked, never its value.
if not os.environ.get("GROQ_API_KEY"):
    stop("this shell does not have the service's environment (GROQ_API_KEY is not set), "
         "so the effective AI_DESCRIPTION_CHARS cannot be verified.")
chars, chars_from = effective_description_chars()
if chars is None:
    stop(f"could not read the effective AI_DESCRIPTION_CHARS ({chars_from}).")
if chars != DESCRIPTION_CHARS:
    stop(f"the effective AI_DESCRIPTION_CHARS is {chars} ({chars_from}), not "
         f"{DESCRIPTION_CHARS}; groups would not match what the model reads.")

TODAY = date.today().isoformat()  # the app uses date.today() on this same server
NOW = datetime.now(UTC)
WEEK_AGO = (NOW - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
P = {"today": TODAY, "pv": prompt_version}

# Exactly what SQLAlchemy compiles for pending_events() on SQLite.
CATEGORIZABLE = """
    e.is_active IS 1 AND e.is_cancelled IS NOT 1 AND e.category_override_id IS NULL
    AND e.archived_at IS NULL AND e.is_recurrence_parent IS 0
    AND e.duplicate_status != 'confirmed_duplicate'
    AND (e.end_date IS NOT NULL AND e.end_date >= :today
         OR e.end_date IS NULL AND e.start_date IS NOT NULL AND e.start_date >= :today)
"""
OUTDATED = """
    (e.category_source != 'ai' OR e.ai_prompt_version IS NULL
     OR e.ai_prompt_version != :pv OR e.ai_label_status = 'stale')
    AND (e.ai_label_status IS NULL OR e.ai_label_status != 'needs_review')
"""
WAITING_SQL = f"FROM events e WHERE {CATEGORIZABLE} AND {OUTDATED}"


def health_waiting() -> int | None:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=15) as response:
            body = json.load(response)
        value = body["checks"]["ai_categorization"].get("waiting")
        return int(value) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def parse_waiting(typed: str) -> int | None:
    """A typed reading: 1 to MAX_ANSWER_DIGITS ASCII digits, nothing else.
    str.isdigit() is not enough (it accepts superscript and other Unicode
    digits, some of which int() rejects), so each character is checked."""
    typed = typed.strip()
    if not 1 <= len(typed) <= MAX_ANSWER_DIGITS or not set(typed) <= ASCII_DIGITS:
        return None
    try:
        return int(typed)
    except ValueError:
        return None


def ask_waiting(moment: str) -> int | None:
    """Manual mode: one reading typed by hand at the moment it is needed.
    Anything invalid (including no input) gives None, so the caller stops."""
    print(f"Read ai_categorization.waiting on /health/ready now ({moment}).")
    try:
        typed = input("/health/ready waiting: ")
    except (EOFError, UnicodeDecodeError):
        return None
    return parse_waiting(typed)


def reading(moment: str) -> int | None:
    return ask_waiting(moment) if manual else health_waiting()


manual = args.manual_health
before = reading("just before the script's own count")
if before is None:
    stop("no valid /health/ready reading before the script's own count.")
own = con.execute(f"SELECT COUNT(*) {WAITING_SQL}", P).fetchone()[0]
after = reading("the script's own count has just finished")

print(f"As of {NOW:%Y-%m-%d %H:%M} UTC; today {TODAY}; running code PROMPT_VERSION "
      f"{prompt_version}; AI_DESCRIPTION_CHARS {chars} ({chars_from}); {DB_PATH} opened "
      "read-only (write probes refused)")
print(f"Waiting: /health/ready before {before}; this script {own}; /health/ready after "
      f"{after}{' (entered by hand)' if manual else ''}")
if before is None or after is None:
    stop("no valid /health/ready reading. If the site cannot be fetched from here, run "
         "again with --manual-health and type each reading when asked.")
if before != after:
    stop(f"the queue changed during the measurement (/health/ready {before} before, {after} "
         "after). Run again.")
if own != before:
    stop(f"this script counts {own} waiting events but /health/ready shows {before} both "
         "before and after, so the filters differ.")
print("Waiting count matches production exactly (before == script == after). This")
print("checks the number of waiting events, not that the same events were waiting at")
print("each reading: it is a consistency check, not a transactional snapshot.")
print('"Identical" below means identical category-relevant content (title, description,')
print("source category, venue as the model receives them), excluding unique event ids.\n")
check_memory()

# Town and source names (small tables).
town_names = dict(con.execute("SELECT id, name FROM cities"))
site_cols = {row[1] for row in con.execute("PRAGMA table_info(websites)")}
site_name_sql = (
    "COALESCE(NULLIF(source_display_name, ''), name)"
    if "source_display_name" in site_cols else "name"
)
site_names = dict(con.execute(f"SELECT id, {site_name_sql} FROM websites"))


def town(city_id) -> str:
    return f"{town_names.get(city_id, '?')} ({city_id})"


def source(site_id) -> str:
    return f"{(site_names.get(site_id) or '?')[:40]} ({site_id})"


# --- 2. Digests --------------------------------------------------------------


def _clean(value, limit):
    """Copy of app.services.ai_categorizer._clean."""
    text = " ".join((value or "").split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def model_digest(title, description, source_category, venue) -> bytes:
    """Experimental: the per-event payload of _event_payload (id left out)."""
    entry = {"title": _clean(title, 200)}
    sc = _clean(source_category, 100)
    if sc:
        entry["source_category"] = sc
    v = _clean(venue, 120)
    if v:
        entry["venue"] = v
    d = _clean(description, DESCRIPTION_CHARS)
    if d:
        entry["description"] = d
    raw = json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).digest()[:16]


def production_input_hash(title, description, source_category, venue) -> str:
    """Copy of app.services.ai_label_state.ai_input_hash (unchanged-words check only)."""
    parts = [" ".join((x or "").split()) for x in (title, description, source_category, venue)]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


# --- 3. Streaming aggregation ------------------------------------------------
# Grouped at the finest level (model input + town + source) and rolled up for
# coarser keys. Kept small on purpose: categories are a single id until a
# second one appears, and start slots, titles and override categories are
# stored only for groups that need them.


class Group:
    __slots__ = ("waiting", "labeled", "recent", "cats", "slots", "title", "override_cats",
                 "unknown_model")

    def __init__(self):
        self.waiting = 0
        self.labeled = 0
        self.recent = 0
        self.cats = None  # None, one category id, or {category id: count}
        self.slots = None  # start (date, time) of waiting events
        self.title = None  # only for groups with waiting events
        self.override_cats = None
        self.unknown_model = 0  # labels with ai_model NULL: information only

    def add_slot(self, slot) -> None:
        if self.slots is None:
            self.slots = set()
        self.slots.add(slot)

    def add_cat(self, cat, n: int = 1) -> None:
        if self.cats is None and n == 1:
            self.cats = cat
            return
        if not isinstance(self.cats, dict):
            self.cats = {} if self.cats is None else {self.cats: 1}
        self.cats[cat] = self.cats.get(cat, 0) + n

    def cat_counts(self) -> dict:
        if self.cats is None:
            return {}
        return self.cats if isinstance(self.cats, dict) else {self.cats: 1}

    def add_overrides(self, cats) -> None:
        if self.override_cats is None:
            self.override_cats = set()
        self.override_cats |= cats


# Group keys are packed into one bytes object (digest, town id, source id) to
# keep them small: key[:16] is the model input, key[:24] adds the town.
_IDS = struct.Struct(">qq")


def gkey(digest: bytes, city, site) -> bytes:
    return digest + _IDS.pack(-1 if city is None else city, -1 if site is None else site)


def split(key: bytes):
    city, site = _IDS.unpack(key[16:])
    return key[:16], (None if city == -1 else city), (None if site == -1 else site)


groups: dict[bytes, Group] = defaultdict(Group)


def seen(g: Group, created_at) -> None:
    if (created_at or "") >= WEEK_AGO:
        g.recent += 1


TEXT_COLS = "e.title, e.description, e.source_category, e.venue"
waiting_kinds = Counter()
for row in con.execute(
    f"""SELECT e.id, {TEXT_COLS}, e.city_id, e.website_id, e.start_date, e.start_time,
               e.created_at, e.category_source, e.ai_label_status {WAITING_SQL}""",
    P,
):
    _eid, t, d, sc, v, city, site, sd, st, created, src, status = row
    g = groups[gkey(model_digest(t, d, sc, v), city, site)]
    g.waiting += 1
    g.add_slot((sd, st))
    waiting_kinds[
        "stale (words changed)" if status == "stale"
        else "older prompt" if src == "ai"
        else "provisional" if src == "ai_provisional" else "never labeled"
    ] += 1
    if g.title is None:
        g.title = (t or "")[:TITLE_KEEP]
    seen(g, created)
    Rows.tick()

# Existing labels a category could be reused from: final main-model (120B)
# labels for the current prompt, not stale, not in needs-review, words
# unchanged since labeling, and no administrator override. Hidden and past
# events are included (a weekly series' earlier date has the same text), but
# only their category is counted, never their visibility.
label_stats = Counter()
for row in con.execute(
    """SELECT e.id, e.title, e.description, e.source_category, e.venue, e.city_id,
              e.website_id, e.created_at, e.category_id, e.ai_input_hash, e.ai_model,
              e.is_active, e.start_date, e.end_date
       FROM events e
       WHERE e.category_source = 'ai' AND e.ai_prompt_version = :pv
         AND (e.ai_label_status IS NULL
              OR e.ai_label_status NOT IN ('stale', 'needs_review'))
         AND e.category_override_id IS NULL
         AND e.category_id IS NOT NULL
         AND e.archived_at IS NULL AND e.is_recurrence_parent IS 0
         AND e.ai_input_hash IS NOT NULL""",
    P,
):
    _eid, t, d, sc, v, city, site, created, cat, stored_hash, model, active, sd, ed = row
    Rows.tick()
    if model is None and production_input_hash(t, d, sc, v) == stored_hash:
        unknown = groups.get(gkey(model_digest(t, d, sc, v), city, site))
        if unknown is not None and unknown.waiting:
            unknown.unknown_model += 1
    if model != MAIN_MODEL:
        label_stats[f"skipped, model {model!r}"] += 1
        continue
    if production_input_hash(t, d, sc, v) != stored_hash:
        label_stats["skipped, words changed since labeling"] += 1
        continue
    g = groups[gkey(model_digest(t, d, sc, v), city, site)]
    g.labeled += 1
    g.add_cat(cat)
    label_stats["usable 120B labels"] += 1
    label_stats["  on visible events" if active else "  on hidden events"] += 1
    ends = ed or sd
    if ends is not None and str(ends) < TODAY:
        label_stats["  on past events"] += 1
    seen(g, created)

# Administrator overrides: never a reuse source. Kept only to show how often
# a reused AI category would contradict an administrator's correction.
override_count = 0
for row in con.execute(
    f"""SELECT {TEXT_COLS}, e.city_id, e.website_id, e.category_override_id
        FROM events e WHERE e.category_override_id IS NOT NULL AND e.archived_at IS NULL"""
):
    t, d, sc, v, city, site, override = row
    key = gkey(model_digest(t, d, sc, v), city, site)
    if key in groups:
        groups[key].add_overrides({override})
    override_count += 1
    Rows.tick()
con.close()
check_memory()

# --- 4. Analysis: category agreement (computed, not printed yet) -------------


def rollup_k2() -> dict:
    out: dict = defaultdict(Group)
    for i, (key, g) in enumerate(groups.items(), 1):
        r = out[key[:24]]
        r.waiting += g.waiting
        r.labeled += g.labeled
        for cat, n in g.cat_counts().items():
            r.add_cat(cat, n)
        if r.title is None:
            r.title = g.title
        if g.override_cats:
            r.add_overrides(g.override_cats)
        r.unknown_model += g.unknown_model
        if i % CHECK_EVERY == 0:
            check_memory()
    return out


def bucket(n: int) -> str:
    return "1" if n == 1 else "2" if n == 2 else "3-4" if n <= 4 else "5-9" if n <= 9 else "10+"


BUCKETS = ("1", "2", "3-4", "5-9", "10+")
BANDS = ("at least 80%", "two thirds to 80%", "over half to two thirds", "half or less")


def analyse(rolled: dict) -> dict:
    """Summarise one grouping level into a few counters (no per-group data
    is kept apart from at most 12 example titles)."""
    # 1. all eligible labels agree; 2. they disagree; 3. no label, repeated in
    # the queue; 4. no label, single waiting event.
    r = {
        "agree": Counter(),  # groups, waiting, labels
        "agree_by_support": {b: Counter() for b in BUCKETS},
        "conflict": Counter(),
        "conflict_kind": Counter(),  # "majority" (top > half) or "no majority"
        "conflict_waiting_kind": Counter(),
        "conflict_top_share": Counter(),  # waiting events by top-category share band
        "repeated": Counter(),
        "single": Counter(),
        "unknown_only": Counter(),  # no eligible label, but a no-model-name label matches
        "override_hits": 0,
        "examples": [],  # a few conflicting groups to look at
    }
    for i, g in enumerate(rolled.values(), 1):
        if i % CHECK_EVERY == 0:
            check_memory()
        if not g.waiting:
            continue
        if g.override_cats:
            r["override_hits"] += g.waiting
        if g.labeled:
            counts = g.cat_counts()
            if len(counts) == 1:
                r["agree"]["groups"] += 1
                r["agree"]["waiting"] += g.waiting
                r["agree"]["labels"] += g.labeled
                b = r["agree_by_support"][bucket(g.labeled)]
                b["groups"] += 1
                b["waiting"] += g.waiting
            else:
                top = max(counts.values())
                share = top / g.labeled
                kind = "majority" if top * 2 > g.labeled else "no majority"
                r["conflict"]["groups"] += 1
                r["conflict"]["waiting"] += g.waiting
                r["conflict"]["labels"] += g.labeled
                r["conflict_kind"][kind] += 1
                r["conflict_waiting_kind"][kind] += g.waiting
                band = (BANDS[0] if share >= 0.8 else BANDS[1] if share >= 2 / 3
                        else BANDS[2] if top * 2 > g.labeled else BANDS[3])
                r["conflict_top_share"][band] += g.waiting
                if len(r["examples"]) < 12:
                    r["examples"].append((g.waiting, g.labeled,
                                          sorted(counts.values(), reverse=True), g.title))
        else:
            if g.waiting >= 2:
                r["repeated"]["groups"] += 1
                r["repeated"]["waiting"] += g.waiting
                r["repeated"]["copies"] += g.waiting - 1
            else:
                r["single"]["groups"] += 1
                r["single"]["waiting"] += g.waiting
            if g.unknown_model:
                r["unknown_only"]["groups"] += 1
                r["unknown_only"]["waiting"] += g.waiting
    return r


# K3 first (the existing groups), then K2 (a temporary roll-up, freed at once).
results = {"K3": analyse(groups)}
check_memory()
k2_groups = rollup_k2()
results["K2"] = analyse(k2_groups)
del k2_groups
check_memory()

# --- 5. Final queue consistency check (after all K2 and K3 aggregation) ------
# The analysis above is trusted only if the waiting count on /health/ready is
# still the one the script started from. Nothing has been printed yet.

final = reading("all K2 and K3 aggregation has finished")
print(f"Final check: /health/ready waiting {final} after all aggregation; original {before}"
      f"{' (entered by hand)' if manual else ''}")
if final is None:
    stop("could not read the final /health/ready waiting count after aggregation, so it "
         "cannot be confirmed that the queue stayed the same during the measurement. Run again.")
if final != before:
    stop(f"the queue changed during the measurement: /health/ready showed {before} waiting "
         f"when the script started and {final} after all K2 and K3 aggregation. Events were "
         "labeled, added or removed while the script read the database, so the K2 and K3 "
         "numbers would mix two different queues. Run again (ideally just after a "
         "labeling batch, away from 00:00 UTC).")
print("Final check passed: the waiting count is unchanged from the start of the run to the")
print("end of all K2 and K3 aggregation (a count check, not a transactional snapshot).\n")

# --- 6. Report ----------------------------------------------------------------

print(f"Waiting for 120B: {own}")
print(f"Eligible 120B labels: {label_stats['usable 120B labels']} "
      f"(visible {label_stats['  on visible events']}, hidden {label_stats['  on hidden events']}, "
      f"past {label_stats['  on past events']}); administrator overrides (never a source): "
      f"{override_count}")
for name, value in sorted(label_stats.items()):
    if name.startswith("skipped"):
        print(f"  {name}: {value}")

for level in ("K2", "K3"):
    r = results[level]
    label = ("same content + same town" if level == "K2"
             else "same content + same town + same source")
    agree, conflict, repeated, single = r["agree"], r["conflict"], r["repeated"], r["single"]
    total = agree["waiting"] + conflict["waiting"] + repeated["waiting"] + single["waiting"]

    print(f"\n== {level}: {label} ==")
    print(f"  waiting events accounted for: {total} of {own}")
    print("  1. All eligible labels agree on one category:")
    print(f"     {agree['groups']} texts, {agree['waiting']} waiting events, "
          f"{agree['labels']} supporting labels")
    print("     by number of supporting labels: texts / waiting events")
    for b in BUCKETS:
        c = r["agree_by_support"][b]
        print(f"       {b:>4} label(s): {c['groups']:5d} / {c['waiting']:5d}")
    print("  2. Eligible labels disagree:")
    print(f"     {conflict['groups']} conflicting texts, {conflict['waiting']} waiting events, "
          f"{conflict['labels']} supporting labels")
    print(f"     most common category has a majority (over half): "
          f"{r['conflict_kind']['majority']} texts / "
          f"{r['conflict_waiting_kind']['majority']} waiting; "
          f"no majority (tie or plurality): {r['conflict_kind']['no majority']} texts / "
          f"{r['conflict_waiting_kind']['no majority']} waiting")
    print("     waiting events by the most common category's share:")
    for band in BANDS:
        print(f"       {band:>24}: {r['conflict_top_share'][band]}")
    print("  3. No eligible label, repeated inside the waiting queue:")
    print(f"     {repeated['groups']} texts, {repeated['waiting']} waiting events; one per text "
          f"still goes to 120B, so {repeated['copies']} copies could follow its answer")
    print("  4. No eligible label, single waiting event (always sent to 120B):")
    print(f"     {single['groups']} texts / {single['waiting']} waiting events")
    print(f"  Waiting events whose text matches an overridden event: {r['override_hits']}")
    print(f"  Information only: of groups 3 and 4, {r['unknown_only']['groups']} texts / "
          f"{r['unknown_only']['waiting']} waiting events match a current-prompt label with "
          "no stored model name (not eligible)")
    if r["examples"]:
        print("  Sample conflicting texts: waiting, labels, labels per category, title")
        for waiting, labeled, split_counts, title in r["examples"]:
            print(f"    {waiting:4d} {labeled:4d}  {split_counts}  {title}")

print("\nKeep/hide: NOT analysed and never reused. A reused category would still need its")
print("own keep/hide decision; the campus and audience sweeps run per event regardless.")
print(f"\nMemory: this script peaked at about {peak['own']:.0f} MB; container working set "
      f"peaked at about {peak['working']:.0f} MB of {limit0:.0f} MB during the run.")
