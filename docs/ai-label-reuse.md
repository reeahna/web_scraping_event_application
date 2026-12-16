# AI category reuse

Many waiting events are word-for-word repeats of events the AI labeler has
already categorized (a weekly class, a recurring meeting). Category reuse gives
such an event the category that earlier labels agree on, so the Groq quota goes
to events the model has not seen.

It is controlled by `AI_LABEL_REUSE_MODE`:

| Mode | What happens |
|---|---|
| `off` (default) | Nothing. Labeling works exactly as before. |
| `shadow` | Reuse decisions are recorded in `ai_label_reuses`, but no event changes and every event is still sent to the model. When the model answers, its category is stored next to the decision so the two can be compared. |
| `on` | Reused categories are written to events, and the model is asked once per group of identical words. |

Changing the mode in production needs explicit approval. The digest backfill
(below) needs approval too.

## The rules

- **Key.** Two events match only when the town, the source and the
  category-relevant content are all the same. The content digest is a sha256 of
  exactly what the model reads (title, description up to `AI_DESCRIPTION_CHARS`,
  source category, venue), without the event id. An event with no town or no
  source is never reused.
- **History.** A waiting event gets a category from history only when at least
  three eligible labels in its group exist and all of them give the same
  category. Any disagreement sends the event to the model. There is no majority
  vote. The minimum of three is in code, not a setting.
- **Queue.** Copies waiting together go to the model once. When the model's
  answer for the one it saw is "keep" and that event is still visible, the copies
  get its category, provided every other eligible label in the group agrees.
- **Category only.** Reuse never changes `is_active` or any visibility field.
  The model's keep or hide answer is never copied.
- **G1.** No reuse from a group that holds a hidden event, an event waiting for
  review or an administrator override.
- **G2.** A fresh answer is copied only when it said "keep" and the event is
  still visible.
- **G3.** Reused labels (`ai_label_origin` set) never count as support. Only
  labels the main model gave with the current prompt count.
- Prompt, model, batch size and description length are unchanged.

## When it runs

The scheduler runs the historical sweep (up to 100 waiting events per tick) and
the daily re-check at the start of each categorization tick and during the
model's rate-limit cooldown. Queue copies are handled straight after each model
batch commits. Every group is decided and written in its own write-locked
transaction (SQLite `BEGIN IMMEDIATE`, PostgreSQL `SELECT ... FOR UPDATE` plus
an advisory lock on the group key), with every check repeated inside it, so an
override or re-scrape cannot land between the checks and the write. A failing
group rolls back alone.

The sweep remembers each waiting event it looked at (`ai_reuse_checks`, with the
group key it was looked at under) and skips it until the event changes. When the
model labels any event, the marks of that event's whole group are removed, so the
next sweep looks at the group again with the new label counted: it may now reach
three agreeing labels, or a new conflicting label keeps the event on the model
path. This runs in every mode, so marks left from a shadow period never go stale.

## Re-checking and reverting

Each reused label is re-checked about once a day against its complete group
(town, source and digest), not a sample. It is marked stale and goes back to the
model when the words changed, the group gained a blocker (hidden event, override,
needs review), the categories no longer agree, or fewer than three original
supporting labels remain. If the model has since labeled the event itself, the
reuse record is closed.

The AI labeling admin page has a "Category reuse" section with the last 24
hours' counts and a Revert button per reused event. Reverting restores the
event's previous category and labeling state exactly. From the command line,
in `backend/`:

```bash
python scripts/ai_label_reuse.py revert --event 1234
python scripts/ai_label_reuse.py revert --since 2026-12-10T00:00:00
```

## Digest backfill

Labels made before this feature have no stored digest. Until they are
backfilled, the sweep simply finds fewer groups. The backfill only fills
`ai_content_digest` and does not touch `updated_at`:

```bash
python scripts/ai_label_reuse.py backfill          # count only
python scripts/ai_label_reuse.py backfill --apply  # write
```
