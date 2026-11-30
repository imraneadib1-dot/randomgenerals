"""SQLite persistence layer.

Replaces the three flat JSON files (chat_data.json, credits.json,
users.json) with one real database: app.db, plain SQLite so there's
nothing to install or run - the whole "server" is a file on disk, same
as the JSON files were, but now with a schema, indices, and atomic
transactions instead of hand-rolled read-modify-write-the-whole-file.

app.py keeps working with the same in-memory dicts (THREADS/CREDITS/USERS)
it always has - only load_threads()/save_threads()/etc underneath change
where those dicts come from. That keeps this a storage-layer swap, not a
rewrite of every route that touches them.
"""
import json
import os
import sqlite3
import threading

# Overridable so a deployment can point the database at persistent
# storage. On a container host the working directory is usually
# ephemeral - it's recreated on every rebuild, taking accounts and
# conversations with it - so being able to move this to a mounted volume
# is the difference between a demo and something people can keep using.
DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.db"),
)
_db_dir = os.path.dirname(os.path.abspath(DB_PATH))
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)

# Old JSON files - read once, on first launch, to carry existing chats,
# credits, and accounts into the new database. Never written again after.
_LEGACY_FILES = {
    "threads": "chat_data.json",
    "credits": "credits.json",
    "users": "users.json",
}

_GUEST_OWNER = "guest"  # sentinel row in `credits` for the shared, signed-out pool

# ONE CONNECTION PER THREAD, not one per process.
#
# It was one shared connection with check_same_thread=False, and gunicorn
# runs eight threads. Writes took _lock; reads did not - load_credits and
# every other SELECT called conn.execute() straight off the shared
# object. Two threads using one sqlite3 connection at the same moment is
# undefined, and what it actually produced was:
#
#     sqlite3.InterfaceError: bad parameter or other API misuse
#
# on /api/usage and /api/credits, intermittently, for real visitors. The
# parameter was fine every time; the connection was busy.
#
# Locking the reads too would fix the crash and serialise every request
# in the process behind one mutex. A connection each is better and is
# what WAL was already enabled for: WAL allows many readers alongside
# one writer, across connections, which is exactly this workload.
#
# _lock stays, for the multi-statement full-replace saves. Those DELETE
# every row and reinsert, and two of them interleaving would be a mess
# regardless of how many connections are involved.
_lock = threading.RLock()
_local = threading.local()

# Schema creation and migration run once per process, not once per
# thread. Guarded by its own lock so the second thread to arrive waits
# for the first to finish rather than racing it through CREATE TABLE.
_init_lock = threading.Lock()
_initialised = False


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                TEXT PRIMARY KEY,
    email             TEXT UNIQUE NOT NULL,
    -- Left over from the old email/password signup flow, before this app
    -- switched to Google sign-in only. Always empty for accounts created
    -- since - kept (rather than dropped) so this migration doesn't have
    -- to touch every existing row.
    password_hash     TEXT NOT NULL DEFAULT '',
    google_id         TEXT,
    plan              TEXT NOT NULL DEFAULT 'free',
    created           TEXT NOT NULL,
    stripe_customer_id TEXT,
    -- Subscription state mirrored from Stripe via the webhook. Stripe is
    -- the source of truth; these are a local cache so the account UI can
    -- show a renewal date without an API round-trip on every page load.
    stripe_subscription_id TEXT,
    subscription_status    TEXT,
    current_period_end     TEXT,
    cancel_at_period_end   INTEGER NOT NULL DEFAULT 0,
    -- The same mirror for Paddle, which is the processor that is
    -- actually live. These were written to the in-memory user dict by
    -- the webhook and to nowhere else, so every restart forgot who was
    -- a customer: invoices came back empty and "manage plan" had
    -- nothing to manage.
    paddle_customer_id     TEXT,
    paddle_subscription_id TEXT,
    kelviq_subscription_id TEXT,
    creem_customer_id      TEXT,
    creem_subscription_id  TEXT,
    -- occurred_at of the last subscription event APPLIED. Paddle does
    -- not guarantee delivery order and redelivers on failure; an event
    -- older than this one is acknowledged and ignored, which is what
    -- stops a replayed "active" from re-granting a cancelled plan.
    subscription_updated_at TEXT,
    -- Who the account belongs to. Collected at signup and editable on
    -- the profile page.
    name TEXT NOT NULL DEFAULT '',
    -- Stored as the birth year rather than an age, because an age is
    -- wrong within twelve months of being written and nothing ever
    -- updates it. The current age is derived when needed.
    birth_year INTEGER,
    -- The hash of the key other apps use to reach this account: the
    -- Blender add-on, MCP clients, anything OpenAI-compatible. Only the
    -- hash - a key that can be read back off the server is one a server
    -- compromise hands out. It lived in the in-memory dict alone until
    -- this column existed, so restarting the app revoked every key.
    api_key_hash    TEXT,
    api_key_created TEXT
);

CREATE TABLE IF NOT EXISTS credits (
    owner_id     TEXT PRIMARY KEY,   -- a user's id, or 'guest' for the shared pool
    balance      INTEGER NOT NULL,
    starting     INTEGER NOT NULL,
    plan         TEXT NOT NULL DEFAULT 'free',
    last_refill  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_log (
    -- One row per owner per UTC day, so a chart is a single indexed read
    -- rather than a scan over every message ever sent. Counters only -
    -- nothing here records WHAT was asked, just how much.
    owner_id TEXT NOT NULL,
    day      TEXT NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    credits  INTEGER NOT NULL DEFAULT 0,
    -- Tokens the model generated for this owner that day (eval_count),
    -- for Settings > Usage.
    tokens   INTEGER NOT NULL DEFAULT 0,
    -- Images a model was shown for this owner that day, for the Free
    -- plan's daily cap (features.py vision_images_per_day).
    images   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_id, day)
);

CREATE TABLE IF NOT EXISTS notification_prefs (
    owner_id TEXT NOT NULL,
    event    TEXT NOT NULL,
    channel  TEXT NOT NULL,
    enabled  INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (owner_id, event, channel)
);

CREATE TABLE IF NOT EXISTS prompt_templates (
    id         TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    name       TEXT NOT NULL,
    body       TEXT NOT NULL,
    created    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
    -- One row per owner. NOT columns on `users`: save_users() deletes and
    -- reinserts that whole table, so a column added there has to be
    -- threaded through the schema, the INSERT and the SELECT or it
    -- silently does nothing. That has already cost one bug.
    owner_id        TEXT PRIMARY KEY,
    theme           TEXT    NOT NULL DEFAULT 'system',
    language        TEXT    NOT NULL DEFAULT 'en',
    timezone        TEXT    NOT NULL DEFAULT 'UTC',
    -- NULL means "use the server default", which is different from a
    -- value that happens to equal it: clearing a field must not pin it.
    default_model   TEXT,
    temperature     REAL,
    top_p           REAL,
    max_tokens      INTEGER,
    system_prompt   TEXT    NOT NULL DEFAULT '',
    web_search      INTEGER NOT NULL DEFAULT 1,
    tools_enabled   INTEGER NOT NULL DEFAULT 1,
    retention_days  INTEGER,
    avatar_url      TEXT    NOT NULL DEFAULT '',
    bio             TEXT    NOT NULL DEFAULT '',
    -- What to be called, separate from the account's legal-ish name on
    -- `users`. Kept here rather than in localStorage, where it lived
    -- before: a preference about how you are addressed should follow
    -- the account to another machine, not the browser.
    nickname        TEXT    NOT NULL DEFAULT '',
    -- Free text, offered as a list. Folded into the system prompt so
    -- answers can assume the right amount of background.
    work_role       TEXT    NOT NULL DEFAULT '',
    -- Reading preference for the chat column.
    chat_font       TEXT    NOT NULL DEFAULT 'sans',
    updated         TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    -- The id in the cookie. Server-side rows are what make "log out that
    -- other device" mean anything: a bare signed cookie carrying a user
    -- id cannot be revoked, because the server never learns it exists.
    id         TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    created    TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    ip         TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_owner ON sessions(owner_id);

CREATE TABLE IF NOT EXISTS provider_keys (
    -- RECOVERABLE, unlike users.api_key_hash. That one is hashed because
    -- it is only ever compared; this one has to be replayed upstream, so
    -- it is encrypted and the nonce is stored beside it.
    owner_id    TEXT NOT NULL,
    provider    TEXT NOT NULL,
    ciphertext  BLOB NOT NULL,
    nonce       BLOB NOT NULL,
    last_four   TEXT NOT NULL DEFAULT '',
    created     TEXT NOT NULL,
    last_used   TEXT,
    PRIMARY KEY (owner_id, provider)
);

CREATE TABLE IF NOT EXISTS mfa_enrollment (
    owner_id     TEXT PRIMARY KEY,
    secret_ct    BLOB NOT NULL,
    secret_nonce BLOB NOT NULL,
    -- Enrolment is two-step on purpose. Marking it confirmed before a
    -- code has been verified locks out anyone whose authenticator failed
    -- to take the secret.
    confirmed    INTEGER NOT NULL DEFAULT 0,
    created      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mfa_backup_codes (
    owner_id  TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    used_at   TEXT,
    PRIMARY KEY (owner_id, code_hash)
);

CREATE TABLE IF NOT EXISTS password_resets (
    -- SEPARATE FROM verification_codes, DELIBERATELY.
    --
    -- That table is keyed by email alone, so sharing it would mean a
    -- code mailed to prove "this address is mine" could be replayed to
    -- set a new password - two very different levels of authority behind
    -- one six-digit number. It would also mean requesting one silently
    -- cancelled a pending other.
    email      TEXT PRIMARY KEY,
    code       TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    -- Guessing budget. Six digits is a million combinations, which is a
    -- lot for a person and nothing for a script, so the code dies after
    -- a handful of wrong tries rather than waiting out its clock.
    attempts   INTEGER NOT NULL DEFAULT 0,
    -- When the last code was sent, so a request cannot be repeated
    -- endlessly to flood somebody's inbox.
    sent_at    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS verification_codes (
    email       TEXT PRIMARY KEY,
    code        TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    -- Guessing budget, as password_resets has. This table had none.
    attempts    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS memories (
    id       TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    content  TEXT NOT NULL,
    created  TEXT NOT NULL
);

-- Video generations used, per owner, per calendar month.
--
-- Deliberately NOT a column on `credits`. Credits refill on a timer and
-- are meant to be spent; this counts something that costs real money per
-- use and must not refill, roll over, or be reachable by waiting two
-- hours. Keeping them in separate tables makes that difference
-- structural rather than a rule someone has to remember.
--
-- `month` is 'YYYY-MM'. Storing the period rather than a reset timestamp
-- means there is no scheduled job to run and no clock to drift: the row
-- for a past month simply stops being the one that is read.
-- 3D models (model3d.py): one row per image- or text-to-3D job, from
-- the upload to a GLB on disk. `glb` is the file's name under
-- static/models3d once it is saved and checked.
CREATE TABLE IF NOT EXISTS model_jobs (
    id         TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    status     TEXT NOT NULL,              -- queued | running | done | failed
    source     TEXT NOT NULL,              -- image | text
    prompt     TEXT NOT NULL DEFAULT '',
    image      TEXT NOT NULL DEFAULT '',   -- the input picture, under static/
    resolution TEXT NOT NULL DEFAULT '512',
    provider   TEXT NOT NULL DEFAULT '',
    stage      TEXT NOT NULL DEFAULT '',   -- what it is doing, for the progress line
    glb        TEXT NOT NULL DEFAULT '',
    glb_bytes  INTEGER NOT NULL DEFAULT 0,
    error      TEXT NOT NULL DEFAULT '',
    quota_key  TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL,
    updated    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_jobs_owner ON model_jobs(owner_id, created);

CREATE TABLE IF NOT EXISTS video_quota (
    owner_id TEXT NOT NULL,
    month    TEXT NOT NULL,
    used     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_id, month)
);

CREATE TABLE IF NOT EXISTS video_jobs (
    -- One row per generation, from submission to a clip on disk.
    --
    -- This used to be a dict in app.py: a restart forgot every running
    -- job (the provider kept rendering, nobody was left to collect the
    -- result), and there was no history - the bay showed the last clip
    -- and nothing before it. The row is the record; the poller in
    -- videogen.py advances it; the dashboard lists it.
    id            TEXT PRIMARY KEY,
    owner_id      TEXT NOT NULL,
    backend       TEXT NOT NULL,          -- higgsfield | pixverse | huggingface
    provider_ref  TEXT,                   -- the provider's own job id
    -- queued -> running -> validating -> done | failed
    status        TEXT NOT NULL DEFAULT 'queued',
    prompt        TEXT NOT NULL,          -- what the person typed
    enhanced      TEXT,                   -- what was sent, if enhanced
    negative      TEXT,
    params_json   TEXT NOT NULL DEFAULT '{}',
    seed          INTEGER,
    url           TEXT,                   -- what the provider returned
    local_path    TEXT,                   -- the copy this server keeps
    width         INTEGER,
    height        INTEGER,
    duration      REAL,
    bytes         INTEGER,
    error         TEXT,
    -- Timeline lines for the dashboard's live log, JSON list of
    -- [iso_time, text]. Appended, never rewritten.
    log_json      TEXT NOT NULL DEFAULT '[]',
    created       TEXT NOT NULL,
    updated       TEXT NOT NULL,
    finished      TEXT,
    -- When the poller should look again, so a slow render is not asked
    -- about every three seconds for fifteen minutes.
    next_poll     TEXT,
    polls         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_video_jobs_owner
    ON video_jobs(owner_id, created);

CREATE TABLE IF NOT EXISTS openrouter_spend (
    -- One row per UTC day, site-wide. Not per user: the ceiling exists
    -- to protect one bank account, and a per-user cap would still let a
    -- hundred signups spend a hundred times the limit.
    day TEXT PRIMARY KEY,
    usd REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS channel_stats (
    -- One row per reply, about the CHANNEL rather than the person: which
    -- provider and model answered, how long the first token took, how
    -- long the whole reply took, how many tokens came back, and whether
    -- it worked. agents/router.py reads the last few minutes of this to
    -- decide who to ask next; the dashboard reads a day of it. Nothing
    -- here says what was asked. Pruned after seven days.
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model    TEXT NOT NULL,
    ok       INTEGER NOT NULL,
    ttft     REAL,
    total    REAL,
    tokens   INTEGER,
    reason   TEXT,
    created  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_channel_stats_created
    ON channel_stats(created);

CREATE TABLE IF NOT EXISTS reply_feedback (
    -- A thumb on a reply. Keyed by the reply's place in its thread, so
    -- a second thumb on the same reply replaces the first. The question
    -- and the answer are kept, truncated, because a thumbs-down with
    -- nothing to look at is a number rather than a lesson -
    -- agents/evaluate.py turns these into cases the owner can review.
    owner_id  TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    msg_index INTEGER NOT NULL,
    vote      INTEGER NOT NULL,
    note      TEXT,
    provider  TEXT,
    model     TEXT,
    mode      TEXT,
    question  TEXT,
    answer    TEXT,
    created   TEXT NOT NULL,
    PRIMARY KEY (owner_id, thread_id, msg_index)
);

CREATE TABLE IF NOT EXISTS site_visits (
    -- Page views, aggregated to (day, path) the moment they happen.
    -- There is no row per request and no row per person: by the time
    -- anything is written it is already a count, so there is nothing
    -- here to link back to anybody even in principle.
    day   TEXT NOT NULL,
    path  TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, path)
);

CREATE TABLE IF NOT EXISTS site_visitors (
    -- One row per distinct visitor per day, so "how many people" can be
    -- answered separately from "how many page loads".
    --
    -- `visitor` is a truncated hash of the caller's IP and user agent
    -- salted with a value that is thrown away at the end of the day
    -- (see visitor_salt). That has three consequences worth stating:
    -- the same person is one row rather than forty; the value cannot be
    -- turned back into an IP address; and the SAME PERSON GETS A NEW
    -- HASH TOMORROW, so this can count today's visitors and can never
    -- follow anyone from one day to the next. That last property is the
    -- reason for the design, not a limitation of it.
    day     TEXT NOT NULL,
    visitor TEXT NOT NULL,
    PRIMARY KEY (day, visitor)
);

CREATE TABLE IF NOT EXISTS visitors_seen (
    -- ALL-TIME distinct visitors, which site_visitors cannot answer.
    --
    -- That table keys on a hash whose salt is destroyed nightly, so the
    -- same person is a different row tomorrow: summing its days counts
    -- one regular reader as thirty people. That is a deliberate
    -- property, not a defect - it is what stops anybody, including this
    -- dashboard, following a visitor from one day to the next - so the
    -- answer has to come from somewhere else rather than by weakening
    -- it.
    --
    -- It comes from the session cookie's own id: the user id for
    -- somebody signed in, or the per-browser guest id the app already
    -- mints to scope credits and threads. Nothing new is stored about
    -- anybody, and no new cookie exists - this counts an identifier the
    -- app was already setting for its own bookkeeping.
    --
    -- WHAT THIS NUMBER IS: distinct browsers that have loaded a page.
    -- A person on a phone and a laptop is two. Someone who clears their
    -- cookies is two. A crawler that presents a browser user agent and
    -- keeps cookies is one, and one that discards them is counted anew
    -- each visit - which is why the bot filter in app.py matters to
    -- this figure and not only to the daily one.
    visitor_key TEXT PRIMARY KEY,
    first_seen  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visitor_days (
    -- DAILY USERS: one row per person per day, keyed on the same
    -- identity as visitors_seen.
    --
    -- The table above answers "how many people, ever" and site_visitors
    -- answers "how many arrivals today", and neither one answers "how
    -- many people used the site today and were they the same ones as
    -- yesterday". That question needs an identity that survives
    -- midnight, which the nightly hash deliberately does not have, and a
    -- row per day, which visitors_seen deliberately does not keep.
    --
    -- So this is the one table here that CAN follow somebody from one
    -- day to the next, and the reason it is allowed to is that it
    -- follows the id the app was already setting to hold their credits
    -- and their threads. Nothing new is stored about anyone: if this
    -- table did not exist, the same identifier would still be in the
    -- same cookie doing the same job.
    --
    -- Rows are written only for a browser that SENT BACK the session
    -- cookie it was given - see _count_visit in app.py. Without that
    -- test, every cookie-less request mints a fresh guest id, and one
    -- crawler walking 500 pages arrives here as 500 daily users.
    day         TEXT NOT NULL,
    visitor_key TEXT NOT NULL,
    PRIMARY KEY (day, visitor_key)
);
CREATE INDEX IF NOT EXISTS idx_visitor_days_key
    ON visitor_days(visitor_key);

CREATE TABLE IF NOT EXISTS visit_salt (
    -- Today's salt, kept only so a restart does not double-count
    -- everybody. Yesterday's is deleted the first time a new day is
    -- seen, which is what makes yesterday's hashes permanently
    -- unreadable rather than merely inconvenient.
    day  TEXT PRIMARY KEY,
    salt TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    -- Real money received, one row per completed Paddle transaction.
    --
    -- Keyed on Paddle's own transaction id because webhooks are
    -- at-least-once: Paddle retries anything that does not return 2xx,
    -- and it retried into a table keyed on anything else would count
    -- the same payment twice. INSERT OR IGNORE plus this key makes a
    -- redelivery a no-op.
    --
    -- Amounts are in MINOR UNITS (cents), as integers, exactly as
    -- Paddle sends them. Storing money as a float is how totals end up
    -- at 1.9899999999999998.
    txn_id   TEXT PRIMARY KEY,
    day      TEXT NOT NULL,
    user_id  TEXT NOT NULL DEFAULT '',
    email    TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'USD',
    -- What the customer was charged, including tax.
    gross    INTEGER NOT NULL DEFAULT 0,
    -- Paddle's cut, and what is actually left to be paid out. These are
    -- the figures worth looking at: gross is not income.
    fee      INTEGER NOT NULL DEFAULT 0,
    earnings INTEGER NOT NULL DEFAULT 0,
    created  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS webhook_events (
    -- Every webhook delivery this app has acted on, by the provider's
    -- own event id. Both Paddle and Stripe deliver at least once and
    -- retry anything that did not answer 2xx, so the same event can
    -- arrive twice minutes apart, or twice at once from two retries.
    --
    -- The payments table already makes a redelivered payment a no-op,
    -- and the occurred_at rule in app.py makes a redelivered Paddle
    -- subscription state a no-op. What neither covered was a Stripe
    -- checkout.session.completed arriving twice: the second one
    -- re-applied the plan and refilled the credits to the cap. This is
    -- the general answer - one row per delivery, and a delivery whose
    -- row already exists is acknowledged and not acted on.
    provider   TEXT NOT NULL,
    event_id   TEXT NOT NULL,
    event_type TEXT NOT NULL DEFAULT '',
    seen       TEXT NOT NULL,
    PRIMARY KEY (provider, event_id)
);

CREATE TABLE IF NOT EXISTS connectors (
    id       TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title    TEXT NOT NULL DEFAULT '',
    kind     TEXT NOT NULL DEFAULT 'link',
    url      TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL DEFAULT '',
    -- The discovered operation list, as JSON. Cached at connect time
    -- rather than re-fetched per message: a spec is a document that
    -- changes on deploys, not per request, and re-downloading it on
    -- every chat turn would add a round trip to someone else's server
    -- before this app could answer anything.
    operations TEXT NOT NULL DEFAULT '[]',
    -- Optional API token. Never leaves the server: load_connectors()
    -- strips it, the same way public_user() strips password_hash, so a
    -- token cannot come back out through the settings panel that put it
    -- in.
    token    TEXT NOT NULL DEFAULT '',
    created  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS custom_instructions (
    owner_id TEXT PRIMARY KEY,
    text     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS threads (
    id       TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    mode     TEXT NOT NULL,
    updated  TEXT NOT NULL,
    -- Whose thread this is: a user's id, or "guest:<random>" for a
    -- signed-out visitor (one per browser session, not one shared pool -
    -- see current_owner_id() in app.py). NULL means it predates this
    -- column and belongs to nobody currently signed in, so it just
    -- won't show up in anyone's list any more.
    owner_id TEXT,
    -- The message list stays one JSON blob per thread rather than a fully
    -- normalized table. Nothing in this app ever queries an individual
    -- message by role/provider/etc - threads are always read and written
    -- whole - so normalizing would add joins with no matching access
    -- pattern to justify them.
    messages_json TEXT NOT NULL DEFAULT '[]',
    -- The project this conversation is filed under, or NULL. Deleting a
    -- project un-files its conversations rather than deleting them.
    project_id TEXT
);

-- Projects: a name that conversations can be filed under, and nothing
-- more. Owned like threads are - a user id or a guest id - so a guest's
-- projects follow them into the account they sign up for.
CREATE TABLE IF NOT EXISTS projects (
    id       TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name     TEXT NOT NULL,
    created  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id, created);

-- Websites the builder made (sitebuilder.py). files_json is the working
-- copy - every revision in the chat replaces it; published_json is the
-- copy served at <slug>.<PUBLISH_DOMAIN>, and changes only when the
-- owner presses Publish. Keeping them apart means a half-finished edit
-- in the chat never reaches the live site by itself.
CREATE TABLE IF NOT EXISTS sites (
    id             TEXT PRIMARY KEY,
    owner_id       TEXT NOT NULL,
    thread_id      TEXT,
    name           TEXT NOT NULL,
    plan_json      TEXT NOT NULL DEFAULT '{}',
    files_json     TEXT NOT NULL DEFAULT '{}',
    version        INTEGER NOT NULL DEFAULT 1,
    slug           TEXT UNIQUE,
    published_json TEXT,
    published_version INTEGER,
    published_at   TEXT,
    created        TEXT NOT NULL,
    updated        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sites_owner ON sites(owner_id, updated);

-- What visitors sent through a published site's forms. The site's own
-- app.py stores the same thing in its own SQLite when self-hosted.
CREATE TABLE IF NOT EXISTS site_submissions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id   TEXT NOT NULL,
    form      TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_site_submissions ON site_submissions(site_id, created);

-- A domain someone owns, connected to one of their published sites
-- (cfsaas.py). One per site; a domain belongs to one site at a time.
-- cf_id is the Cloudflare custom hostname behind it; status is the
-- last word from Cloudflare (waiting / certificate / live / error),
-- info_json the DNS records still to add and any problems.
CREATE TABLE IF NOT EXISTS site_domains (
    domain     TEXT PRIMARY KEY,
    site_id    TEXT NOT NULL UNIQUE,
    owner_id   TEXT NOT NULL,
    cf_id      TEXT,
    status     TEXT NOT NULL DEFAULT 'waiting',
    info_json  TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT,
    created    TEXT NOT NULL
);

-- THE THREE-AGENT WEBSITE BUILDER (agents/orchestrator.py). A workspace
-- is one project: project_json is the orchestrator's Project (files, who
-- wrote each, the contract, the message log, usage). Its runs append to
-- workspace_events, which the page reads with ?after=<id>, so a closed
-- tab or a dropped connection replays exactly what it missed.
-- agent_usage is one row per agent per run: what it cost.
CREATE TABLE IF NOT EXISTS workspaces (
    id           TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    request      TEXT NOT NULL DEFAULT '',
    project_json TEXT NOT NULL DEFAULT '{}',
    state        TEXT NOT NULL DEFAULT 'new',
    created      TEXT NOT NULL,
    updated      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workspaces_owner ON workspaces(owner_id, updated);
CREATE TABLE IF NOT EXISTS workspace_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    data_json    TEXT NOT NULL,
    created      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workspace_events ON workspace_events(workspace_id, id);
CREATE TABLE IF NOT EXISTS agent_usage (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    agent        TEXT NOT NULL,
    models       TEXT NOT NULL DEFAULT '',
    calls        INTEGER NOT NULL DEFAULT 0,
    tokens_in    INTEGER NOT NULL DEFAULT 0,
    tokens_out   INTEGER NOT NULL DEFAULT 0,
    credits      INTEGER NOT NULL DEFAULT 0,
    created      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_usage ON agent_usage(workspace_id, created);

-- A website build as it happens (app.py's _BuildRecorder). Written
-- while the build runs, so a build that stops part-way - the tab
-- closed, the model ran out of room, a provider gave up - still has
-- every file it finished and the one it was writing, and can be
-- continued. files_json holds the code exactly as the model wrote it;
-- state_json what resuming needs (the plan, the photos, which files
-- are finished, which one was part-way). A finished build becomes a
-- row in `sites`; this row stays as its record.
CREATE TABLE IF NOT EXISTS site_builds (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    thread_id     TEXT,
    site_id       TEXT,
    kind          TEXT NOT NULL DEFAULT 'build',
    prompt        TEXT NOT NULL DEFAULT '',
    files_json    TEXT NOT NULL DEFAULT '{}',
    state_json    TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'generating',
    finish_reason TEXT,
    error         TEXT,
    continuations INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_site_builds_owner ON site_builds(user_id, thread_id, updated_at);

-- SKILLS, PLUGINS AND APP CONNECTIONS (extensions.py, mcp_client.py).
--
-- A skill someone wrote: instructions applied when they type /slug, or
-- when a message contains one of its comma-separated trigger words.
CREATE TABLE IF NOT EXISTS user_skills (
    id           TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    slug         TEXT NOT NULL,
    title        TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    instructions TEXT NOT NULL DEFAULT '',
    triggers     TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    created      TEXT NOT NULL,
    updated      TEXT NOT NULL,
    UNIQUE (owner_id, slug)
);

CREATE TABLE IF NOT EXISTS user_plugins (
    owner_id  TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    installed TEXT NOT NULL,
    PRIMARY KEY (owner_id, plugin_id)
);

-- One connected app (an MCP server). The sign-in tokens are kept in
-- `secret` - AES-GCM encrypted under SETTINGS_ENCRYPTION_KEY when the
-- server has one (secret_enc = 1), as plain JSON otherwise - and never
-- leave the server. `tools` is the server's tool list, cached at
-- connect time and refreshed on demand.
CREATE TABLE IF NOT EXISTS app_connections (
    id         TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    app_id     TEXT NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,
    auth_json  TEXT NOT NULL DEFAULT '{}',
    secret     BLOB,
    nonce      BLOB,
    secret_enc INTEGER NOT NULL DEFAULT 0,
    tools_json TEXT NOT NULL DEFAULT '[]',
    status     TEXT NOT NULL DEFAULT 'ok',
    created    TEXT NOT NULL,
    updated    TEXT NOT NULL,
    UNIQUE (owner_id, app_id)
);

-- This site's registration with each app's sign-in server (dynamic
-- client registration), shared by every user: RandomGenerals registers
-- once per app and redirect address, not once per person.
CREATE TABLE IF NOT EXISTS app_clients (
    issuer        TEXT NOT NULL,
    redirect_uri  TEXT NOT NULL,
    client_id     TEXT NOT NULL,
    client_secret TEXT NOT NULL DEFAULT '',
    created       TEXT NOT NULL,
    PRIMARY KEY (issuer, redirect_uri)
);

-- A sign-in in progress: the state sent to the app and the PKCE
-- verifier needed to finish it. Deleted when used; ignored after 15
-- minutes.
CREATE TABLE IF NOT EXISTS app_signins (
    state     TEXT PRIMARY KEY,
    owner_id  TEXT NOT NULL,
    app_id    TEXT NOT NULL,
    verifier  TEXT NOT NULL,
    auth_json TEXT NOT NULL,
    client_id TEXT NOT NULL,
    redirect  TEXT NOT NULL,
    created   REAL NOT NULL
);
"""


def _migrate_columns(conn):
    """Additive column migrations for databases created before a column
    existed. CREATE TABLE IF NOT EXISTS only applies to brand-new tables,
    so a users table from before Stripe billing needs this to pick up
    stripe_customer_id, and a threads table from before per-owner
    isolation needs owner_id."""
    user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if "stripe_customer_id" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN stripe_customer_id TEXT")
        conn.commit()
    if "google_id" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN google_id TEXT")
        conn.commit()
    for col, ddl in (
        ("stripe_subscription_id", "TEXT"),
        ("subscription_status", "TEXT"),
        ("current_period_end", "TEXT"),
        ("cancel_at_period_end", "INTEGER NOT NULL DEFAULT 0"),
        ("name", "TEXT NOT NULL DEFAULT ''"),
        ("birth_year", "INTEGER"),
        ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("paddle_customer_id", "TEXT"),
        ("paddle_subscription_id", "TEXT"),
        ("subscription_updated_at", "TEXT"),
        ("api_key_hash", "TEXT"),
        ("api_key_created", "TEXT"),
        ("kelviq_subscription_id", "TEXT"),
        ("creem_customer_id", "TEXT"),
        ("creem_subscription_id", "TEXT"),
    ):
        if col not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            conn.commit()

    # user_settings grew two columns after it shipped. CREATE TABLE IF
    # NOT EXISTS does nothing to a table that already exists, so without
    # this they would be present on a fresh database and absent on the
    # live one - which is the worst of both.
    settings_cols = {row["name"] for row in
                     conn.execute("PRAGMA table_info(user_settings)")}
    for col, ddl in (("avatar_url", "TEXT NOT NULL DEFAULT ''"),
                     ("bio", "TEXT NOT NULL DEFAULT ''"),
                     ("nickname", "TEXT NOT NULL DEFAULT ''"),
                     ("work_role", "TEXT NOT NULL DEFAULT ''"),
                     ("chat_font", "TEXT NOT NULL DEFAULT 'sans'")):
        if settings_cols and col not in settings_cols:
            conn.execute(
                f"ALTER TABLE user_settings ADD COLUMN {col} {ddl}")
            conn.commit()

    site_cols = {row["name"] for row in conn.execute("PRAGMA table_info(sites)")}
    if site_cols and "published_version" not in site_cols:
        conn.execute("ALTER TABLE sites ADD COLUMN published_version INTEGER")
        conn.commit()

    verify_cols = {row["name"] for row in
                   conn.execute("PRAGMA table_info(verification_codes)")}
    if verify_cols and "attempts" not in verify_cols:
        conn.execute("ALTER TABLE verification_codes ADD COLUMN attempts "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.commit()

    thread_cols = {row["name"] for row in conn.execute("PRAGMA table_info(threads)")}
    if "owner_id" not in thread_cols:
        conn.execute("ALTER TABLE threads ADD COLUMN owner_id TEXT")
        conn.commit()
    if "project_id" not in thread_cols:
        conn.execute("ALTER TABLE threads ADD COLUMN project_id TEXT")
        conn.commit()

    usage_cols = {row["name"] for row in conn.execute("PRAGMA table_info(usage_log)")}
    if usage_cols and "tokens" not in usage_cols:
        conn.execute("ALTER TABLE usage_log ADD COLUMN tokens "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    if usage_cols and "images" not in usage_cols:
        conn.execute("ALTER TABLE usage_log ADD COLUMN images "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.commit()


def _connect():
    """This thread's connection, opening and initialising it if needed."""
    global _initialised

    conn = getattr(_local, "conn", None)
    if conn is not None:
        return conn

    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # readers don't block the writer
    conn.execute("PRAGMA foreign_keys=ON")
    # With several connections there is now a real writer lock to
    # contend for. Waiting five seconds for it beats "database is
    # locked" on a page load; WAL keeps writers rare enough that this
    # should never actually be reached.
    conn.execute("PRAGMA busy_timeout=5000")

    with _init_lock:
        if not _initialised:
            conn.executescript(SCHEMA)
            conn.commit()
            _migrate_columns(conn)
            _migrate_legacy_json(conn)
            _initialised = True

    _local.conn = conn
    return conn


def _migrate_legacy_json(conn):
    """One-time import from the old JSON files into empty tables.

    Runs at most once per table: if `users` already has rows, signup data
    plainly already lives in the database and re-importing would either
    duplicate it or silently overwrite newer accounts with a stale file.
    The check is per-table so a database that already has users but was
    never handed any legacy threads still picks those up.
    """
    base = os.path.dirname(DB_PATH)

    def _read_json(name):
        path = os.path.join(base, _LEGACY_FILES[name])
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    if conn.execute("SELECT 1 FROM threads LIMIT 1").fetchone() is None:
        data = _read_json("threads") or {}
        for tid, t in data.items():
            conn.execute(
                "INSERT OR IGNORE INTO threads (id, title, mode, updated, messages_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (tid, t.get("title", "New chat"), t.get("mode", "chat"),
                 t.get("updated", ""), json.dumps(t.get("messages", []))),
            )

    if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
        data = _read_json("users") or {}
        for uid, u in data.items():
            conn.execute(
                "INSERT OR IGNORE INTO users (id, email, password_hash, plan, created) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, u["email"], u["password_hash"], u.get("plan", "free"),
                 u.get("created", "")),
            )
            c = u.get("credits", {})
            conn.execute(
                "INSERT OR IGNORE INTO credits (owner_id, balance, starting, plan, last_refill) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, c.get("balance", 0), c.get("starting", 0),
                 c.get("plan", u.get("plan", "free")), c.get("last_refill", "")),
            )

    if conn.execute("SELECT 1 FROM credits WHERE owner_id = ?",
                    (_GUEST_OWNER,)).fetchone() is None:
        c = _read_json("credits")
        if c:
            conn.execute(
                "INSERT INTO credits (owner_id, balance, starting, plan, last_refill) "
                "VALUES (?, ?, ?, ?, ?)",
                (_GUEST_OWNER, c.get("balance", 0), c.get("starting", 0),
                 c.get("plan", "free"), c.get("last_refill", "")),
            )

    conn.commit()


# ----------------------------------------------------------------------
# Threads
# ----------------------------------------------------------------------
def load_threads():
    """-> {thread_id: {title, messages, updated, mode, owner_id}}, the
    same shape app.py has always kept in memory as THREADS."""
    conn = _connect()
    rows = conn.execute(
        "SELECT id, title, mode, updated, owner_id, messages_json, project_id "
        "FROM threads").fetchall()
    return {
        r["id"]: {
            "title": r["title"],
            "mode": r["mode"],
            "updated": r["updated"],
            "owner_id": r["owner_id"],
            "messages": json.loads(r["messages_json"]),
            "project_id": r["project_id"],
        }
        for r in rows
    }


def save_thread(tid: str, title: str, mode: str, updated: str,
                owner_id: str | None, messages_json: str,
                project_id: str | None = None) -> None:
    """Write ONE thread, inserting or replacing its row.

    The message list arrives already serialised. app.py builds that
    string under its own lock, so the list cannot change between being
    read and being written - which is the race save_threads() below
    had: it iterated every thread in memory while other requests were
    appending to them.
    """
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO threads (id, title, mode, updated, owner_id, "
            "messages_json, project_id) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET title = excluded.title, "
            "mode = excluded.mode, updated = excluded.updated, "
            "owner_id = excluded.owner_id, "
            "messages_json = excluded.messages_json, "
            "project_id = excluded.project_id",
            (tid, title, mode, updated, owner_id, messages_json, project_id))
        conn.commit()


def delete_thread(tid: str) -> None:
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM threads WHERE id = ?", (tid,))
        conn.commit()


def delete_threads_for(owner_id: str) -> int:
    """Every thread this owner has. -> how many went."""
    conn = _connect()
    with _lock:
        cur = conn.execute("DELETE FROM threads WHERE owner_id = ?",
                           (owner_id,))
        conn.commit()
    return cur.rowcount or 0


def reassign_threads(from_owner: str, to_owner: str) -> int:
    """Hand one owner's threads to another - a guest signing in keeps
    the conversation they started. -> how many moved."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "UPDATE threads SET owner_id = ? WHERE owner_id = ?",
            (to_owner, from_owner))
        conn.commit()
    return cur.rowcount or 0


def save_threads(threads):
    """Replace the whole `threads` table with the contents of `threads`.

    KEPT FOR THE TESTS AND FOR ONE-OFF REPAIRS ONLY. The app writes one
    thread at a time now (save_thread above). This was called on every
    message, and did a DELETE plus a reinsert of every user's every
    thread for each one - while iterating a dict that other requests
    were appending to, which is a "dictionary changed size during
    iteration" waiting for enough traffic to happen.
    """
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM threads")
        conn.executemany(
            "INSERT INTO threads (id, title, mode, updated, owner_id, messages_json, "
            "project_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(tid, t["title"], t.get("mode", "chat"), t["updated"],
              t.get("owner_id"), json.dumps(t["messages"]), t.get("project_id"))
             for tid, t in threads.items()],
        )
        conn.commit()


# ----------------------------------------------------------------------
# Credits - one row per owner_id. A signed-in user's id, or a
# "guest:<random>" id minted per browser session (see current_owner_id()
# in app.py) so guests don't share one pool with every other visitor.
# ----------------------------------------------------------------------
def load_credits(owner_id):
    conn = _connect()
    row = conn.execute("SELECT balance, starting, plan, last_refill FROM credits "
                       "WHERE owner_id = ?", (owner_id,)).fetchone()
    return dict(row) if row else None


def save_credits(owner_id, credits):
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO credits (owner_id, balance, starting, plan, last_refill) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id) DO UPDATE SET "
            "balance=excluded.balance, starting=excluded.starting, "
            "plan=excluded.plan, last_refill=excluded.last_refill",
            (owner_id, credits["balance"], credits["starting"],
             credits["plan"], credits["last_refill"]),
        )
        conn.commit()


def debit(owner_id: str, amount: int) -> int | None:
    """Take `amount` from a balance that can afford it. -> the new
    balance, or None if it could not and NOTHING was taken.

    THE CHECK AND THE TAKE ARE ONE STATEMENT. app.py used to read the
    balance, compare, and write it back - under a Python lock for
    signed-in users, on a fresh copy per request for guests - so two
    requests could both read 20, both pass, and both write. And when
    the balance was short, spend_credits returned False without
    deducting anything, which the callers ignored: a person with a
    balance in the teens was served long replies free, indefinitely.

    For a cost known in advance (an image, a code run). The debit is
    the pre-check; a None here is the 402.
    """
    amount = max(0, int(amount))
    conn = _connect()
    with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE credits SET balance = balance - ? "
                "WHERE owner_id = ? AND balance >= ?",
                (amount, owner_id, amount))
            if cur.rowcount == 0:
                conn.execute("ROLLBACK")
                return None
            row = conn.execute("SELECT balance FROM credits WHERE owner_id = ?",
                               (owner_id,)).fetchone()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return int(row["balance"]) if row else None


def debit_to_floor(owner_id: str, amount: int) -> tuple[int, int]:
    """Take up to `amount`, never below zero. -> (charged, new_balance).

    For a cost known only afterwards - a streamed reply is metered on
    what it generated, and the stream can be abandoned half-way, so it
    cannot be reserved up front without refunding on every exit path.
    A person with 20 credits and a 60-credit reply pays 20 and lands on
    zero: never free, never negative, and two tabs at once can at
    worst each pay down to zero once.
    """
    amount = max(0, int(amount))
    conn = _connect()
    with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT balance FROM credits WHERE owner_id = ?",
                               (owner_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return 0, 0
            balance = int(row["balance"])
            charged = min(amount, max(0, balance))
            if charged:
                conn.execute("UPDATE credits SET balance = balance - ? "
                             "WHERE owner_id = ?", (charged, owner_id))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return charged, balance - charged


def credit(owner_id: str, amount: int) -> int | None:
    """Give `amount` back - a generation that failed after it was paid
    for. -> the new balance, or None if there is no such account."""
    amount = max(0, int(amount))
    conn = _connect()
    with _lock:
        cur = conn.execute("UPDATE credits SET balance = balance + ? "
                           "WHERE owner_id = ?", (amount, owner_id))
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT balance FROM credits WHERE owner_id = ?",
                           (owner_id,)).fetchone()
    return int(row["balance"]) if row else None


# ----------------------------------------------------------------------
# Users (+ their own credits row)
# ----------------------------------------------------------------------
def load_users():
    """-> {user_id: {id, email, password_hash, google_id, plan, created,
    credits, stripe_customer_id}}, the same shape app.py has always kept
    in memory as USERS. password_hash is '' for Google-only accounts."""
    conn = _connect()
    rows = conn.execute(
        "SELECT u.id, u.email, u.password_hash, u.google_id, u.plan, "
        "       u.created, u.stripe_customer_id, u.stripe_subscription_id, "
        "       u.subscription_status, u.current_period_end, "
        "       u.cancel_at_period_end, u.name, u.birth_year, "
        "       u.email_verified, u.paddle_customer_id, "
        "       u.paddle_subscription_id, u.subscription_updated_at, "
        "       u.api_key_hash, u.api_key_created, u.kelviq_subscription_id, "
        "       u.creem_customer_id, u.creem_subscription_id, "
        "       c.balance, c.starting, c.plan AS credit_plan, c.last_refill "
        "FROM users u LEFT JOIN credits c ON c.owner_id = u.id"
    ).fetchall()
    return {
        r["id"]: {
            "id": r["id"],
            "email": r["email"],
            "password_hash": r["password_hash"] or "",
            "google_id": r["google_id"],
            "plan": r["plan"],
            "created": r["created"],
            "stripe_customer_id": r["stripe_customer_id"],
            "stripe_subscription_id": r["stripe_subscription_id"],
            "subscription_status": r["subscription_status"],
            "current_period_end": r["current_period_end"],
            "cancel_at_period_end": bool(r["cancel_at_period_end"]),
            "name": r["name"] or "",
            "birth_year": r["birth_year"],
            "email_verified": bool(r["email_verified"]),
            "paddle_customer_id": r["paddle_customer_id"],
            "paddle_subscription_id": r["paddle_subscription_id"],
            "subscription_updated_at": r["subscription_updated_at"],
            "api_key_hash": r["api_key_hash"],
            "api_key_created": r["api_key_created"],
            "kelviq_subscription_id": r["kelviq_subscription_id"],
            "creem_customer_id": r["creem_customer_id"],
            "creem_subscription_id": r["creem_subscription_id"],
            "credits": {
                "balance": r["balance"],
                "starting": r["starting"],
                "plan": r["credit_plan"],
                "last_refill": r["last_refill"],
            },
        }
        for r in rows
    }


def save_users(users):
    """Replace `users` and their `credits` rows with the contents of
    `users`. Same full-replace reasoning as save_threads()."""
    # Caught here rather than left to the UNIQUE constraint, because the
    # constraint's own message names neither account and arrives after
    # every row has already been deleted. Two entries sharing an address
    # meant this function threw on every call from then on, so nothing
    # about any account could be saved - and it surfaced as a 500 on
    # whichever endpoint next tried. _find_or_create_user() in app.py is
    # what stops them being created; this is what makes it obvious if
    # one ever gets in anyway.
    seen = {}
    for uid, u in users.items():
        email = (u.get("email") or "").strip()
        if not email:
            continue
        if email in seen:
            raise RuntimeError(
                "Refusing to save: %r is on two accounts (%s and %s). "
                "Nothing was written. Merge or remove one of them - see "
                "_find_or_create_user() in app.py for how this is meant "
                "to be prevented." % (email, seen[email], uid))
        seen[email] = uid

    # CREDITS ARE NOT WRITTEN HERE ANY MORE. This used to delete and
    # reinsert every user's credits row on every call - and it was
    # called on every spend, every refill and every /api/credits - so
    # the in-memory copy overwrote the table each time, which is what
    # made the table's own arithmetic (debit, debit_to_floor) impossible
    # to trust. The credits row is authoritative now; save_credits()
    # writes it, and the in-memory copy is refreshed from what the
    # table says after each debit.
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM users")
        for uid, u in users.items():
            # email_verified WAS MISSING HERE, and this function
            # deletes every row before reinserting it - so verifying an
            # address set the flag in memory and the next save threw it
            # away. Anything added to the users table has to be listed
            # in three places: the schema, this INSERT, and the SELECT in
            # load_users(). Miss one and the column silently does
            # nothing.
            conn.execute(
                "INSERT INTO users (id, email, password_hash, google_id, "
                "plan, created, stripe_customer_id, stripe_subscription_id, "
                "subscription_status, current_period_end, "
                "cancel_at_period_end, name, birth_year, email_verified, "
                "paddle_customer_id, paddle_subscription_id, "
                "subscription_updated_at, api_key_hash, api_key_created, "
                "kelviq_subscription_id, creem_customer_id, creem_subscription_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?)",
                (uid, u["email"], u.get("password_hash", ""),
                 u.get("google_id"), u["plan"], u["created"],
                 u.get("stripe_customer_id"), u.get("stripe_subscription_id"),
                 u.get("subscription_status"), u.get("current_period_end"),
                 1 if u.get("cancel_at_period_end") else 0,
                 u.get("name") or "", u.get("birth_year"),
                 1 if u.get("email_verified") else 0,
                 u.get("paddle_customer_id"), u.get("paddle_subscription_id"),
                 u.get("subscription_updated_at"),
                 u.get("api_key_hash"), u.get("api_key_created"),
                 u.get("kelviq_subscription_id"),
                 u.get("creem_customer_id"), u.get("creem_subscription_id")),
            )
        conn.commit()


def save_user(u):
    """Write ONE account's row, by upsert. -> None.

    save_users() above rewrites the whole table - a DELETE of every
    account and a reinsert - and it was what every webhook, profile
    edit and subscription change called. That is O(accounts) per
    event, and one bad row anywhere (the duplicate-email case its own
    comment describes) stops EVERY account from being saved. This
    touches one row, cannot be blocked by any other, and is the call
    the billing paths use now. The column list is the same one; add a
    column to the schema and it must be added here and in save_users
    and in load_users, or it silently does nothing.

    Credits are deliberately not written here, for the reason given
    in save_users.
    """
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO users (id, email, password_hash, google_id, "
            "plan, created, stripe_customer_id, stripe_subscription_id, "
            "subscription_status, current_period_end, "
            "cancel_at_period_end, name, birth_year, email_verified, "
            "paddle_customer_id, paddle_subscription_id, "
            "subscription_updated_at, api_key_hash, api_key_created, "
            "kelviq_subscription_id, creem_customer_id, creem_subscription_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  email=excluded.email, password_hash=excluded.password_hash, "
            "  google_id=excluded.google_id, plan=excluded.plan, "
            "  created=excluded.created, "
            "  stripe_customer_id=excluded.stripe_customer_id, "
            "  stripe_subscription_id=excluded.stripe_subscription_id, "
            "  subscription_status=excluded.subscription_status, "
            "  current_period_end=excluded.current_period_end, "
            "  cancel_at_period_end=excluded.cancel_at_period_end, "
            "  name=excluded.name, birth_year=excluded.birth_year, "
            "  email_verified=excluded.email_verified, "
            "  paddle_customer_id=excluded.paddle_customer_id, "
            "  paddle_subscription_id=excluded.paddle_subscription_id, "
            "  subscription_updated_at=excluded.subscription_updated_at, "
            "  api_key_hash=excluded.api_key_hash, "
            "  api_key_created=excluded.api_key_created, "
            "  kelviq_subscription_id=excluded.kelviq_subscription_id, "
            "  creem_customer_id=excluded.creem_customer_id, "
            "  creem_subscription_id=excluded.creem_subscription_id",
            (u["id"], u["email"], u.get("password_hash", ""),
             u.get("google_id"), u["plan"], u["created"],
             u.get("stripe_customer_id"), u.get("stripe_subscription_id"),
             u.get("subscription_status"), u.get("current_period_end"),
             1 if u.get("cancel_at_period_end") else 0,
             u.get("name") or "", u.get("birth_year"),
             1 if u.get("email_verified") else 0,
             u.get("paddle_customer_id"), u.get("paddle_subscription_id"),
             u.get("subscription_updated_at"),
             u.get("api_key_hash"), u.get("api_key_created"),
             u.get("kelviq_subscription_id"),
                 u.get("creem_customer_id"), u.get("creem_subscription_id")),
        )
        conn.commit()


def webhook_seen(provider: str, event_id: str, event_type: str = "") -> bool:
    """Record one webhook delivery. -> True if it had ALREADY been
    recorded, i.e. this is a redelivery the caller should acknowledge
    and not act on.

    The insert IS the check: two retries of the same event arriving at
    once both try to insert the same primary key and exactly one
    succeeds, which a SELECT-then-INSERT could not promise. An event
    without an id cannot be deduplicated and is reported as new.
    Never raises - a dedupe table that could not be written must not
    stop a payment from being applied; acting twice is the lesser harm.
    """
    if not event_id:
        return False
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    try:
        conn = _connect()
        with _lock:
            cur = conn.execute(
                "INSERT OR IGNORE INTO webhook_events "
                "(provider, event_id, event_type, seen) VALUES (?, ?, ?, ?)",
                (provider, str(event_id), event_type or "", now))
            conn.commit()
            return cur.rowcount == 0
    except Exception:                          # noqa: BLE001
        return False


# ----------------------------------------------------------------------
# Email verification codes - one active code per email, single-use.
# ----------------------------------------------------------------------
def delete_user(user_id, email=None):
    """Remove an account and everything scoped to it. -> rows removed.

    Every table that keys on owner_id is cleared here explicitly rather
    than left to a foreign key: the schema does not declare one for
    threads or credits, so a DELETE on users alone would leave an
    orphaned conversation history keyed to an id nobody can log into -
    invisible, undeletable, and still on disk.

    One transaction, so a failure halfway cannot leave an account that
    is half gone: still able to log in, with its memories missing.
    """
    conn = _connect()
    removed = 0
    with conn:
        for table in ("threads", "projects", "credits", "memories",
                      "custom_instructions", "connectors",
                      "user_settings", "sessions", "provider_keys",
                      "mfa_enrollment", "mfa_backup_codes",
                      "usage_log", "notification_prefs",
                      "prompt_templates"):
            cur = conn.execute(
                "DELETE FROM %s WHERE owner_id = ?" % table, (user_id,))
            removed += cur.rowcount or 0
        cur = conn.execute("DELETE FROM video_quota WHERE owner_id = ?",
                           (user_id,))
        removed += cur.rowcount or 0
        if email:
            conn.execute("DELETE FROM verification_codes WHERE email = ?",
                         (email,))
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        removed += cur.rowcount or 0
    return removed


def openrouter_spend_today(day):
    """Dollars spent on OpenRouter today. 0.0 if nothing yet."""
    conn = _connect()
    row = conn.execute(
        "SELECT usd FROM openrouter_spend WHERE day = ?", (day,)).fetchone()
    return float(row["usd"]) if row else 0.0


def openrouter_add_spend(day, usd):
    """Add to today's total and return the new one.

    UPSERT rather than read-modify-write: two requests finishing at once
    would otherwise both read the old total and the cheaper one would be
    lost, which on a spend counter means undercounting exactly when
    traffic is highest.
    """
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT INTO openrouter_spend (day, usd) VALUES (?, ?) "
            "ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd",
            (day, float(usd)))
    return openrouter_spend_today(day)


def load_connectors(owner_id, with_tokens=False):
    """The apps this owner has connected.

    Tokens are stripped unless the caller explicitly asks. Only the tool
    dispatcher has a reason to see one, and everything else - the
    settings list especially - would otherwise hand a secret back to the
    browser that submitted it.
    """
    conn = _connect()
    rows = conn.execute(
        "SELECT id, title, kind, url, base_url, operations, token, created "
        "FROM connectors WHERE owner_id = ? ORDER BY created",
        (owner_id,)).fetchall()
    out = []
    for r in rows:
        item = {
            "id": r["id"], "title": r["title"], "kind": r["kind"],
            "url": r["url"], "base_url": r["base_url"],
            "created": r["created"],
            "has_token": bool(r["token"]),
        }
        try:
            item["operations"] = json.loads(r["operations"] or "[]")
        except (ValueError, TypeError):
            item["operations"] = []
        if with_tokens:
            item["token"] = r["token"]
        out.append(item)
    return out


def save_connector(owner_id, connector):
    """Insert or replace one connected app."""
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO connectors "
            "(id, owner_id, title, kind, url, base_url, operations, token, "
            " created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (connector["id"], owner_id, connector.get("title", ""),
             connector.get("kind", "link"), connector.get("url", ""),
             connector.get("base_url", ""),
             json.dumps(connector.get("operations") or []),
             connector.get("token", ""), connector.get("created", "")))
    return connector["id"]


def delete_connector(owner_id, connector_id):
    """Scoped to the owner, so an id from another account is a no-op
    rather than someone else's connection being removed."""
    conn = _connect()
    with conn:
        cur = conn.execute(
            "DELETE FROM connectors WHERE id = ? AND owner_id = ?",
            (connector_id, owner_id))
    return (cur.rowcount or 0) > 0


SETTINGS_DEFAULTS = {
    "theme": "system",
    "language": "en",
    "timezone": "UTC",
    "default_model": None,
    "temperature": None,
    "top_p": None,
    "max_tokens": None,
    "system_prompt": "",
    "web_search": 1,
    "tools_enabled": 1,
    "retention_days": None,
    "avatar_url": "",
    "bio": "",
    "nickname": "",
    "work_role": "",
    "chat_font": "sans",
}


def images_today(owner_id):
    """Images shown to a model for this owner today (UTC). Never raises."""
    import datetime as _dt
    day = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    try:
        row = _connect().execute(
            "SELECT images FROM usage_log WHERE owner_id = ? AND day = ?",
            (owner_id, day)).fetchone()
        return int(row["images"]) if row else 0
    except Exception:                          # noqa: BLE001
        return 0


def note_usage(owner_id, credits, messages=1, tokens=0, images=0):
    """Add to today's counters. Never raises.

    Wrapped because this runs on the reply path: a usage counter that
    could not be written must not cost somebody their answer.
    """
    import datetime as _dt
    day = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    try:
        conn = _connect()
        with conn:
            conn.execute(
                "INSERT INTO usage_log (owner_id, day, messages, credits, tokens, images) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(owner_id, day) DO UPDATE SET "
                "  messages = messages + excluded.messages, "
                "  credits  = credits  + excluded.credits, "
                "  tokens   = tokens   + excluded.tokens, "
                "  images   = images   + excluded.images",
                (owner_id, day, messages, int(credits), max(0, int(tokens or 0)),
                 max(0, int(images or 0))))
    except Exception:                          # noqa: BLE001
        pass


def usage_series(owner_id, days=30):
    """-> [{day, messages, credits, tokens}], oldest first, with empty days
    filled in. A chart with holes in it reads as missing data rather
    than as a quiet day."""
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone.utc).date()
    start = today - _dt.timedelta(days=days - 1)
    conn = _connect()
    rows = {r["day"]: r for r in conn.execute(
        "SELECT day, messages, credits, tokens FROM usage_log "
        "WHERE owner_id = ? AND day >= ? ORDER BY day",
        (owner_id, start.isoformat())).fetchall()}
    out = []
    for offset in range(days):
        key = (start + _dt.timedelta(days=offset)).isoformat()
        row = rows.get(key)
        out.append({
            "day": key,
            "messages": row["messages"] if row else 0,
            "credits": row["credits"] if row else 0,
            "tokens": row["tokens"] if row else 0,
        })
    return out


# ------------------------------------------------------- visits and money
#
# Everything below serves the owner's dashboard. Two rules shaped it:
#
#   1. Nothing identifies a visitor. Counts are incremented in place, and
#      the only per-person value is a hash that expires nightly.
#   2. Nothing here may cost anybody a page. Recording a visit runs on
#      every request, so it swallows its own errors - a broken counter
#      must not become a broken site.

def _today():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def visitor_salt(day):
    """Today's salt, creating it once and dropping every older one.

    The delete is the point. While the salt exists, a given IP always
    hashes the same way, so the same person is counted once. Once it is
    gone the day's hashes are permanently unreadable - there is no key
    left to test a guessed IP address against.
    """
    conn = _connect()
    row = conn.execute("SELECT salt FROM visit_salt WHERE day = ?",
                       (day,)).fetchone()
    if row:
        return row["salt"]
    import secrets as _secrets
    salt = _secrets.token_hex(16)
    with conn:
        conn.execute("INSERT OR IGNORE INTO visit_salt (day, salt) "
                     "VALUES (?, ?)", (day, salt))
        conn.execute("DELETE FROM visit_salt WHERE day <> ?", (day,))
    # Re-read: another worker may have won the insert, and both must
    # agree on the salt or the same person is counted twice.
    return conn.execute("SELECT salt FROM visit_salt WHERE day = ?",
                        (day,)).fetchone()["salt"]


def record_visit(path, ip, user_agent):
    """Count one page view, and the visitor behind it. Never raises."""
    try:
        import hashlib as _hashlib
        day = _today()
        salt = visitor_salt(day)
        visitor = _hashlib.sha256(
            ("%s|%s|%s" % (salt, ip or "", user_agent or "")).encode("utf-8")
        ).hexdigest()[:32]
        conn = _connect()
        with conn:
            conn.execute(
                "INSERT INTO site_visits (day, path, views) VALUES (?, ?, 1) "
                "ON CONFLICT(day, path) DO UPDATE SET views = views + 1",
                (day, path))
            conn.execute("INSERT OR IGNORE INTO site_visitors (day, visitor) "
                         "VALUES (?, ?)", (day, visitor))
    except Exception:                          # noqa: BLE001
        pass


def launch_day():
    """The first day this app has any record of. -> "YYYY-MM-DD" or None.

    Taken as the earliest date across the tables that were written from
    the very beginning - accounts, per-day usage counters, and threads.
    NOT from site_visits: counting page views started long after launch,
    so the first visit is the day instrumentation arrived, not the day
    the product did.

    Threads carry only `updated`, so an old thread that was touched
    yesterday reports yesterday. That can only ever make the answer
    LATER than the truth, never earlier, and the other two sources are
    append-only - so the minimum across all three is still the earliest
    day anything is known to have happened.
    """
    conn = _connect()
    candidates = []
    for sql in ("SELECT MIN(substr(created, 1, 10)) FROM users",
                "SELECT MIN(day) FROM usage_log",
                "SELECT MIN(substr(updated, 1, 10)) FROM threads",
                "SELECT MIN(day) FROM payments"):
        try:
            value = conn.execute(sql).fetchone()[0]
        except Exception:                      # noqa: BLE001 - a missing
            continue                           # table must not break this
        if value:
            candidates.append(value)
    return min(candidates) if candidates else None


def first_visit_day():
    """The first day page views were counted at all. -> day or None.

    Separate from launch_day() on purpose. The gap between them is a
    period the app existed and was not counting visitors, and drawing
    that as zeroes would read as "nobody came" when it means "nobody
    was looking".
    """
    conn = _connect()
    row = conn.execute("SELECT MIN(day) FROM site_visits").fetchone()
    return row[0] if row and row[0] else None


def _span(days=None, since=None):
    """-> (start_day, number_of_days), whichever way the caller asked.

    `since` wins when given, so a dashboard can ask for "everything from
    launch" without knowing today's date or doing the arithmetic.
    """
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone.utc).date()
    if since:
        try:
            start = _dt.date.fromisoformat(since)
        except (ValueError, TypeError):
            start = today
        # A future or malformed start would give a negative range.
        if start > today:
            start = today
        return start.isoformat(), (today - start).days + 1
    n = max(1, int(days or 30))
    return (today - _dt.timedelta(days=n - 1)).isoformat(), n


def visit_series(days=30, since=None):
    """-> [{day, views, visitors, counted}], oldest first.

    `counted` says whether the app was recording visits that day. A day
    before instrumentation existed has views 0 like a genuinely quiet
    day, and the two mean completely different things - so the flag
    travels with the row rather than being inferred later from a zero.
    """
    import datetime as _dt
    start, n = _span(days, since)
    conn = _connect()
    views = dict(conn.execute(
        "SELECT day, SUM(views) FROM site_visits WHERE day >= ? "
        "GROUP BY day", (start,)).fetchall())
    people = dict(conn.execute(
        "SELECT day, COUNT(*) FROM site_visitors WHERE day >= ? "
        "GROUP BY day", (start,)).fetchall())
    began = first_visit_day()
    out = []
    for offset in range(n):
        key = (_dt.date.fromisoformat(start)
               + _dt.timedelta(days=offset)).isoformat()
        out.append({"day": key,
                    "views": views.get(key, 0),
                    "visitors": people.get(key, 0),
                    "counted": bool(began and key >= began)})
    return out


def note_visitor(visitor_key):
    """Record that this browser has been seen - ever, and today.

    INSERT OR IGNORE, so the row keeps the FIRST time rather than the
    latest - which is what makes visitors_seen a count of visitors
    rather than a log of visits. Today's row goes to visitor_days,
    where the repetition is the point: two tables because "how many
    people ever" and "how many people today" are different questions,
    and only the second one needs a row per day.

    Never raises.
    """
    if not visitor_key:
        return
    key = str(visitor_key)[:200]
    day = _today()
    try:
        conn = _connect()
        # The read is the whole point of doing it this way. This runs on
        # every page load, and after somebody's first one of the day
        # both rows already exist - so the common case is a primary-key
        # lookup that takes no write lock at all, rather than an INSERT
        # OR IGNORE that takes one to decide it has nothing to do.
        if conn.execute("SELECT 1 FROM visitor_days WHERE day = ? "
                        "AND visitor_key = ?", (day, key)).fetchone():
            return
        # Both rows in one transaction: they are only ever true
        # together, and a browser present in one table and missing from
        # the other would make "new today" wrong in a way nothing would
        # catch. Writing visitor_days LAST is what makes the read above
        # a safe shortcut for both.
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO visitors_seen (visitor_key, first_seen)"
                " VALUES (?, ?)", (key, _dt_now().isoformat()))
            conn.execute("INSERT OR IGNORE INTO visitor_days "
                         "(day, visitor_key) VALUES (?, ?)", (day, key))
    except sqlite3.OperationalError:
        # A database from before one of these tables existed. Reads can
        # survive that by showing nothing; a write cannot, because
        # nothing is what they would then keep showing.
        _repair_schema()
    except Exception:                          # noqa: BLE001
        pass


def _dt_now():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def visitors_all_time():
    """-> {total, registered, guests, first_seen}.

    Split because the two halves mean different things: a registered
    count is people who chose to make an account, and the guest count is
    browsers that never did.
    """
    rows = _read("SELECT COUNT(*), "
                 "  SUM(CASE WHEN visitor_key LIKE 'guest:%' THEN 1 ELSE 0 END), "
                 "  MIN(first_seen) FROM visitors_seen")
    total, guests, first = rows[0] if rows else (0, 0, None)
    total, guests = total or 0, guests or 0
    return {"total": total, "guests": guests,
            "registered": total - guests, "first_seen": first}


_repaired = False


def _repair_schema():
    """Re-apply SCHEMA to a database that is missing a table. -> bool.

    Normally dead code: _connect() runs SCHEMA at process start and every
    statement in it is IF NOT EXISTS, so a table added in a new version
    appears the moment the app restarts.

    It is here for the case where that did not happen - a worker still
    holding a connection from before a deploy, a database file swapped
    underneath a running process - because the symptom is otherwise a
    500 on the whole dashboard from one missing counter, and a page that
    reports visitors and money should not fall over because the newest
    chart has nowhere to read from.

    Runs at most once per process. If the schema is not the problem,
    running it again on every page load would turn a broken query into a
    broken query that also writes.
    """
    global _repaired
    if _repaired:
        return False
    _repaired = True
    try:
        conn = _connect()
        conn.executescript(SCHEMA)
        conn.commit()
        return True
    except Exception:                          # noqa: BLE001
        return False


def _read(sql, params=()):
    """A dashboard read that must never cost the page. -> rows.

    Same reasoning as launch_day(), which already tolerates a table it
    cannot find: this is a read-only view of counters, so a counter that
    is not there yet is an empty chart and not an error page. The schema
    gets one chance to fix itself first, which is what turns "no such
    table: visitor_days" from permanent into a single blank page load.
    """
    try:
        return _connect().execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        if _repair_schema():
            try:
                return _connect().execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                pass
        return []


def daily_users_began():
    """The first day daily users were counted at all. -> day or None.

    The counterpart of first_visit_day() for the newer table: days
    before this one have no rows, and drawing them as zero would say
    nobody used the site rather than nobody was counting.
    """
    rows = _read("SELECT MIN(day) FROM visitor_days")
    return rows[0][0] if rows and rows[0][0] else None


def _bucket_sql(column, bucket):
    """SQL that maps a day column to the day its bucket starts on.

    Weeks are grouped in SQL rather than by summing days afterwards,
    because distinct people do not add up: somebody who came Monday and
    Thursday is one weekly user and two daily ones, and summing the days
    would report them twice.
    """
    if bucket != "week":
        return column
    # strftime('%w') is 0 for Sunday, so adding 6 and taking mod 7
    # rotates the week onto Monday - the same Monday that
    # dashboard._bucket labels its rows with, so the charts line up.
    return ("date({c}, '-' || ((CAST(strftime('%w', {c}) AS INTEGER) + 6) "
            "% 7) || ' days')").format(c=column)


def daily_user_series(days=None, since=None, bucket="day"):
    """-> [{day, users, new, returning, signed_in, guests, counted}].

    `users` is a DISTINCT count inside each bucket, never a sum, so a
    weekly row is people-that-week and not visits-that-week.

    `new` is somebody whose first_seen falls inside the bucket. It comes
    from visitors_seen rather than from this table's own earliest row,
    which matters at the boundary: visitors_seen has history from before
    daily counting existed, so a regular reader on the first day of this
    chart is correctly returning rather than being greeted as new.
    """
    import datetime as _dt
    start, n = _span(days, since)
    rows = _read(
        "SELECT b.bucket, COUNT(DISTINCT b.visitor_key), "
        "  COUNT(DISTINCT CASE WHEN substr(vs.first_seen, 1, 10) >= b.bucket "
        "                      THEN b.visitor_key END), "
        "  COUNT(DISTINCT CASE WHEN b.visitor_key NOT LIKE 'guest:%' "
        "                      THEN b.visitor_key END) "
        "FROM (SELECT visitor_key, " + _bucket_sql("day", bucket) + " AS bucket"
        "      FROM visitor_days WHERE day >= ?) b "
        "LEFT JOIN visitors_seen vs ON vs.visitor_key = b.visitor_key "
        "GROUP BY b.bucket", (start,))
    found = {r[0]: r for r in rows}
    began = daily_users_began()

    out = []
    seen = set()
    for offset in range(n):
        d = _dt.date.fromisoformat(start) + _dt.timedelta(days=offset)
        if bucket == "week":
            first = d - _dt.timedelta(days=d.weekday())
            last = first + _dt.timedelta(days=6)
        else:
            first = last = d
        key = first.isoformat()
        if key in seen:
            continue
        seen.add(key)
        row = found.get(key)
        users = row[1] if row else 0
        new = row[2] if row else 0
        signed = row[3] if row else 0
        out.append({
            "day": key,
            "users": users,
            "new": new,
            "returning": users - new,
            "signed_in": signed,
            "guests": users - signed,
            # A week counts as counted if ANY day in it was - the same
            # rule the other charts use, so the hatching lines up.
            "counted": bool(began and last.isoformat() >= began),
        })
    return out


def daily_user_totals():
    """Today at a glance, plus the rolling actives. -> dict.

    active_7 and active_30 are distinct people across the whole window,
    not an average of daily figures. One person who visits every day is
    one active user, which is the entire point of the number.
    """
    import datetime as _dt
    today = _today()

    def since_days(back):
        start = (_dt.date.fromisoformat(today)
                 - _dt.timedelta(days=back)).isoformat()
        rows = _read("SELECT COUNT(DISTINCT visitor_key) FROM "
                     "visitor_days WHERE day >= ?", (start,))
        return rows[0][0] if rows else 0

    rows = _read(
        "SELECT COUNT(*), "
        "  SUM(CASE WHEN substr(vs.first_seen, 1, 10) >= vd.day "
        "           THEN 1 ELSE 0 END), "
        "  SUM(CASE WHEN vd.visitor_key NOT LIKE 'guest:%' "
        "           THEN 1 ELSE 0 END) "
        "FROM visitor_days vd "
        "LEFT JOIN visitors_seen vs ON vs.visitor_key = vd.visitor_key "
        "WHERE vd.day = ?", (today,))
    # COUNT(*) is already distinct: (day, visitor_key) is the key.
    row = rows[0] if rows else (0, 0, 0)
    total, new, signed = row[0] or 0, row[1] or 0, row[2] or 0

    yesterday = (_dt.date.fromisoformat(today)
                 - _dt.timedelta(days=1)).isoformat()
    seen_yesterday = _read("SELECT COUNT(*) FROM visitor_days WHERE day = ?",
                           (yesterday,))
    counted_days = _read("SELECT COUNT(DISTINCT day) FROM visitor_days")
    return {
        "today": total,
        "new": new,
        "returning": total - new,
        "signed_in": signed,
        "guests": total - signed,
        "yesterday": seen_yesterday[0][0] if seen_yesterday else 0,
        "active_7": since_days(6),
        "active_30": since_days(29),
        "began": daily_users_began(),
        "days_counted": counted_days[0][0] if counted_days else 0,
    }


def visit_totals():
    conn = _connect()
    total = conn.execute("SELECT COALESCE(SUM(views), 0) "
                         "FROM site_visits").fetchone()[0]
    today = conn.execute("SELECT COALESCE(SUM(views), 0) FROM site_visits "
                         "WHERE day = ?", (_today(),)).fetchone()[0]
    today_people = conn.execute("SELECT COUNT(*) FROM site_visitors "
                                "WHERE day = ?", (_today(),)).fetchone()[0]
    # Distinct visitors cannot be summed across days - the same person
    # has a different hash each day, so a sum counts one regular reader
    # as thirty people. All-time uniques are not knowable by design, and
    # saying so is better than printing a number that means nothing.
    return {"views_total": total, "views_today": today,
            "visitors_today": today_people}


def top_pages(days=30, limit=8, since=None):
    start, _n = _span(days, since)
    return [{"path": r[0], "views": r[1]} for r in _connect().execute(
        "SELECT path, SUM(views) FROM site_visits WHERE day >= ? "
        "GROUP BY path ORDER BY 2 DESC LIMIT ?", (start, limit)).fetchall()]


def record_payment(txn_id, user_id, email, currency, gross, fee, earnings,
                   created):
    """Record one completed payment. Idempotent, and never raises.

    INSERT OR IGNORE rather than upsert: Paddle redelivers webhooks, and
    a completed transaction's totals do not change afterwards, so the
    first write is the true one and a retry has nothing to add.
    """
    try:
        conn = _connect()
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO payments (txn_id, day, user_id, "
                "email, currency, gross, fee, earnings, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (txn_id, (created or "")[:10] or _today(), user_id or "",
                 email or "", currency or "USD", int(gross or 0),
                 int(fee or 0), int(earnings or 0), created or ""))
        return True
    except Exception:                          # noqa: BLE001
        return False


def payment_totals():
    """-> {currency: {gross, fee, earnings, count}} plus a payment count.

    Grouped by currency because Paddle settles in the customer's
    currency: adding a EUR payment to a USD one gives a number that is
    not an amount of money in any currency.
    """
    conn = _connect()
    rows = conn.execute(
        "SELECT currency, COUNT(*), COALESCE(SUM(gross), 0), "
        "COALESCE(SUM(fee), 0), COALESCE(SUM(earnings), 0) "
        "FROM payments GROUP BY currency").fetchall()
    by_currency = {r[0]: {"count": r[1], "gross": r[2], "fee": r[3],
                          "earnings": r[4]} for r in rows}
    return {"by_currency": by_currency,
            "count": sum(v["count"] for v in by_currency.values())}


def payment_series(days=30, since=None):
    import datetime as _dt
    start, n = _span(days, since)
    have = {r[0]: (r[1], r[2]) for r in _connect().execute(
        "SELECT day, COUNT(*), COALESCE(SUM(earnings), 0) FROM payments "
        "WHERE day >= ? GROUP BY day", (start,)).fetchall()}
    out = []
    for offset in range(n):
        key = (_dt.date.fromisoformat(start)
               + _dt.timedelta(days=offset)).isoformat()
        count, earnings = have.get(key, (0, 0))
        out.append({"day": key, "payments": count, "earnings": earnings})
    return out


def recent_payments(limit=10):
    return [dict(r) for r in _connect().execute(
        "SELECT txn_id, day, email, currency, gross, fee, earnings "
        "FROM payments ORDER BY created DESC LIMIT ?", (limit,)).fetchall()]


def request_totals():
    """AI requests, from the counters the app already keeps."""
    conn = _connect()
    total = conn.execute("SELECT COALESCE(SUM(messages), 0), "
                         "COALESCE(SUM(credits), 0) FROM usage_log").fetchone()
    today = conn.execute("SELECT COALESCE(SUM(messages), 0) FROM usage_log "
                         "WHERE day = ?", (_today(),)).fetchone()[0]
    return {"messages_total": total[0], "credits_total": total[1],
            "messages_today": today}


def request_series(days=30, since=None):
    """Site-wide AI requests per day - usage_series() without the owner
    filter, which is the shape the dashboard needs and the per-account
    settings panel does not."""
    import datetime as _dt
    start, n = _span(days, since)
    have = {r[0]: (r[1], r[2]) for r in _connect().execute(
        "SELECT day, COALESCE(SUM(messages), 0), COALESCE(SUM(credits), 0) "
        "FROM usage_log WHERE day >= ? GROUP BY day", (start,)).fetchall()}
    out = []
    for offset in range(n):
        key = (_dt.date.fromisoformat(start)
               + _dt.timedelta(days=offset)).isoformat()
        messages, credits = have.get(key, (0, 0))
        out.append({"day": key, "messages": messages, "credits": credits})
    return out


# --------------------------------------------------------- notifications
NOTIFICATION_EVENTS = ("usage_limit", "product_update", "security_alert")
NOTIFICATION_CHANNELS = ("email", "in_app")

# Security warnings cannot be switched off. Somebody who has just had
# their password changed by an intruder is exactly who must be told, and
# a preference that silences that is a preference against the person's
# own interest.
NOTIFICATION_LOCKED = {("security_alert", "email")}


def load_notification_prefs(owner_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT event, channel, enabled FROM notification_prefs "
        "WHERE owner_id = ?", (owner_id,)).fetchall()
    saved = {(r["event"], r["channel"]): bool(r["enabled"]) for r in rows}
    out = []
    for event in NOTIFICATION_EVENTS:
        for channel in NOTIFICATION_CHANNELS:
            locked = (event, channel) in NOTIFICATION_LOCKED
            out.append({
                "event": event,
                "channel": channel,
                "enabled": True if locked else saved.get((event, channel), True),
                "locked": locked,
            })
    return out


def save_notification_pref(owner_id, event, channel, enabled):
    if (event, channel) in NOTIFICATION_LOCKED:
        return False
    if event not in NOTIFICATION_EVENTS or channel not in NOTIFICATION_CHANNELS:
        return False
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO notification_prefs "
            "(owner_id, event, channel, enabled) VALUES (?, ?, ?, ?)",
            (owner_id, event, channel, 1 if enabled else 0))
    return True


# ------------------------------------------------------ prompt templates
def list_templates(owner_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, name, body, created FROM prompt_templates "
        "WHERE owner_id = ? ORDER BY created DESC", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def save_template(owner_id, tid, name, body, created):
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO prompt_templates "
            "(id, owner_id, name, body, created) VALUES (?, ?, ?, ?, ?)",
            (tid, owner_id, name, body, created))


def delete_template(owner_id, tid):
    conn = _connect()
    with conn:
        cur = conn.execute(
            "DELETE FROM prompt_templates WHERE id = ? AND owner_id = ?",
            (tid, owner_id))
    return (cur.rowcount or 0) > 0


def load_settings(owner_id):
    """This owner's settings, with defaults filled in for a new account."""
    conn = _connect()
    row = conn.execute(
        # Every key in SETTINGS_DEFAULTS must appear here. The dict
        # comprehension below reads the row by those names, so a default
        # added without a matching column in this SELECT raises
        # IndexError on the next read - which is exactly what adding
        # avatar_url and bio did.
        "SELECT theme, language, timezone, default_model, temperature, "
        "       top_p, max_tokens, system_prompt, web_search, "
        "       tools_enabled, retention_days, avatar_url, bio, "
        "       nickname, work_role, chat_font, updated "
        "FROM user_settings WHERE owner_id = ?", (owner_id,)).fetchone()
    if not row:
        out = dict(SETTINGS_DEFAULTS)
        out["updated"] = ""
        return out
    # .keys() rather than row[k] straight: a missing column is then a
    # named, findable error instead of a bare IndexError from sqlite3.
    have = set(row.keys())
    missing = [k for k in SETTINGS_DEFAULTS if k not in have]
    if missing:
        raise RuntimeError(
            "load_settings: %s in SETTINGS_DEFAULTS but not in the SELECT "
            "above. Add the column to all three places." % ", ".join(missing))
    out = {k: row[k] for k in SETTINGS_DEFAULTS}
    out["web_search"] = bool(row["web_search"])
    out["tools_enabled"] = bool(row["tools_enabled"])
    out["updated"] = row["updated"]
    return out


def save_settings(owner_id, changes, updated):
    """Sparse update: only the given keys are written.

    UPSERT rather than read-modify-write, so two tabs saving different
    fields at the same moment cannot have one silently overwrite the
    other with the values it loaded minutes ago.
    """
    fields = [k for k in changes if k in SETTINGS_DEFAULTS]
    if not fields:
        return load_settings(owner_id)
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT INTO user_settings (owner_id) VALUES (?) "
            "ON CONFLICT(owner_id) DO NOTHING", (owner_id,))
        assignments = ", ".join("%s = ?" % f for f in fields)
        conn.execute(
            "UPDATE user_settings SET %s, updated = ? WHERE owner_id = ?"
            % assignments,
            [changes[f] for f in fields] + [updated, owner_id])
    return load_settings(owner_id)


# ------------------------------------------------------------ sessions
def create_session(sid, owner_id, now, ip="", user_agent=""):
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO sessions "
            "(id, owner_id, created, last_seen, ip, user_agent, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (sid, owner_id, now, now, ip[:64], (user_agent or "")[:300]))
    return sid


def session_is_live(sid, owner_id):
    """False for a revoked, missing, or reassigned session.

    owner_id is checked too: a session id that survived into another
    account's cookie must not authenticate anybody.
    """
    conn = _connect()
    row = conn.execute(
        "SELECT revoked_at FROM sessions WHERE id = ? AND owner_id = ?",
        (sid, owner_id)).fetchone()
    return bool(row) and not row["revoked_at"]


def touch_session(sid, now):
    conn = _connect()
    with conn:
        conn.execute("UPDATE sessions SET last_seen = ? WHERE id = ?",
                     (now, sid))


def list_sessions(owner_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, created, last_seen, ip, user_agent FROM sessions "
        "WHERE owner_id = ? AND revoked_at IS NULL "
        "ORDER BY last_seen DESC", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def revoke_session(owner_id, sid, now):
    conn = _connect()
    with conn:
        cur = conn.execute(
            "UPDATE sessions SET revoked_at = ? "
            "WHERE id = ? AND owner_id = ? AND revoked_at IS NULL",
            (now, sid, owner_id))
    return (cur.rowcount or 0) > 0


def revoke_other_sessions(owner_id, keep_sid, now):
    conn = _connect()
    with conn:
        cur = conn.execute(
            "UPDATE sessions SET revoked_at = ? "
            "WHERE owner_id = ? AND id != ? AND revoked_at IS NULL",
            (now, owner_id, keep_sid))
    return cur.rowcount or 0


# ------------------------------------------------------ provider keys
def save_provider_key(owner_id, provider, ciphertext, nonce, last_four, now):
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO provider_keys "
            "(owner_id, provider, ciphertext, nonce, last_four, created, "
            " last_used) VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (owner_id, provider, ciphertext, nonce, last_four, now))


def list_provider_keys(owner_id):
    """Metadata only. The ciphertext never leaves this module by accident
    - a caller that needs the secret asks for it by name."""
    conn = _connect()
    rows = conn.execute(
        "SELECT provider, last_four, created, last_used FROM provider_keys "
        "WHERE owner_id = ? ORDER BY provider", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def get_provider_key_row(owner_id, provider):
    conn = _connect()
    return conn.execute(
        "SELECT ciphertext, nonce FROM provider_keys "
        "WHERE owner_id = ? AND provider = ?", (owner_id, provider)).fetchone()


def touch_provider_key(owner_id, provider, now):
    conn = _connect()
    with conn:
        conn.execute(
            "UPDATE provider_keys SET last_used = ? "
            "WHERE owner_id = ? AND provider = ?", (now, owner_id, provider))


def delete_provider_key(owner_id, provider):
    conn = _connect()
    with conn:
        cur = conn.execute(
            "DELETE FROM provider_keys WHERE owner_id = ? AND provider = ?",
            (owner_id, provider))
    return (cur.rowcount or 0) > 0


# ---------------------------------------------------------------- MFA
def save_mfa_enrollment(owner_id, ct, nonce, now):
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO mfa_enrollment "
            "(owner_id, secret_ct, secret_nonce, confirmed, created) "
            "VALUES (?, ?, ?, 0, ?)", (owner_id, ct, nonce, now))


def get_mfa_enrollment(owner_id):
    conn = _connect()
    return conn.execute(
        "SELECT secret_ct, secret_nonce, confirmed, created "
        "FROM mfa_enrollment WHERE owner_id = ?", (owner_id,)).fetchone()


def confirm_mfa(owner_id):
    conn = _connect()
    with conn:
        conn.execute("UPDATE mfa_enrollment SET confirmed = 1 "
                     "WHERE owner_id = ?", (owner_id,))


def disable_mfa(owner_id):
    conn = _connect()
    with conn:
        conn.execute("DELETE FROM mfa_enrollment WHERE owner_id = ?",
                     (owner_id,))
        conn.execute("DELETE FROM mfa_backup_codes WHERE owner_id = ?",
                     (owner_id,))


def save_backup_codes(owner_id, hashes):
    conn = _connect()
    with conn:
        conn.execute("DELETE FROM mfa_backup_codes WHERE owner_id = ?",
                     (owner_id,))
        conn.executemany(
            "INSERT INTO mfa_backup_codes (owner_id, code_hash, used_at) "
            "VALUES (?, ?, NULL)", [(owner_id, h) for h in hashes])


def unused_backup_codes(owner_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT code_hash FROM mfa_backup_codes "
        "WHERE owner_id = ? AND used_at IS NULL", (owner_id,)).fetchall()
    return [r["code_hash"] for r in rows]


def spend_backup_code(owner_id, code_hash, now):
    conn = _connect()
    with conn:
        cur = conn.execute(
            "UPDATE mfa_backup_codes SET used_at = ? "
            "WHERE owner_id = ? AND code_hash = ? AND used_at IS NULL",
            (now, owner_id, code_hash))
    return (cur.rowcount or 0) > 0


# ------------------------------------------------------------ history
def delete_threads_older_than(owner_id, cutoff_iso):
    """Retention policy. Returns how many threads went."""
    conn = _connect()
    with conn:
        cur = conn.execute(
            "DELETE FROM threads WHERE owner_id = ? AND updated < ?",
            (owner_id, cutoff_iso))
    return cur.rowcount or 0


def save_password_reset(email, code, expires_at, sent_at):
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO password_resets "
            "(email, code, expires_at, attempts, sent_at) "
            "VALUES (?, ?, ?, 0, ?)",
            (email, code, expires_at, sent_at))


def get_password_reset(email):
    conn = _connect()
    return conn.execute(
        "SELECT email, code, expires_at, attempts, sent_at "
        "FROM password_resets WHERE email = ?", (email,)).fetchone()


def bump_password_reset_attempts(email):
    """-> the new attempt count, after this one."""
    conn = _connect()
    with conn:
        conn.execute(
            "UPDATE password_resets SET attempts = attempts + 1 "
            "WHERE email = ?", (email,))
    row = get_password_reset(email)
    return int(row["attempts"]) if row else 0


def delete_password_reset(email):
    conn = _connect()
    with conn:
        conn.execute("DELETE FROM password_resets WHERE email = ?", (email,))


def save_verification_code(email, code, expires_at):
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO verification_codes (email, code, expires_at, attempts) "
            "VALUES (?, ?, ?, 0) "
            "ON CONFLICT(email) DO UPDATE SET code=excluded.code, "
            "expires_at=excluded.expires_at, attempts=0",
            (email, code, expires_at),
        )
        conn.commit()


def bump_verification_attempts(email):
    """One more wrong guess. -> the new count."""
    conn = _connect()
    with _lock:
        conn.execute("UPDATE verification_codes SET attempts = attempts + 1 "
                     "WHERE email = ?", (email,))
        conn.commit()
        row = conn.execute("SELECT attempts FROM verification_codes "
                           "WHERE email = ?", (email,)).fetchone()
    return int(row["attempts"]) if row else 0


def get_verification_code(email):
    """-> {code, expires_at} or None."""
    conn = _connect()
    row = conn.execute(
        "SELECT code, expires_at FROM verification_codes WHERE email = ?",
        (email,),
    ).fetchone()
    return dict(row) if row else None


def delete_verification_code(email):
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM verification_codes WHERE email = ?", (email,))
        conn.commit()


# ----------------------------------------------------------------------
# Memory - short facts the AI has been told to remember about an owner
# (signed-in user or guest session), plus one free-text "custom
# instructions" block per owner. Both get folded into the system prompt
# on every chat (see app.py's _memory_context_block) so they carry across
# separate conversations, the same idea as ChatGPT's Memory / Custom
# Instructions.
# ----------------------------------------------------------------------
def video_used(owner_id, month):
    """How many generations this owner has spent in `month`."""
    conn = _connect()
    row = conn.execute(
        "SELECT used FROM video_quota WHERE owner_id=? AND month=?",
        (owner_id, month)).fetchone()
    return row["used"] if row else 0


# ------------------------------------------------------------ video jobs
_VIDEO_JOB_COLS = (
    "id", "owner_id", "backend", "provider_ref", "status", "prompt",
    "enhanced", "negative", "params_json", "seed", "url", "local_path",
    "width", "height", "duration", "bytes", "error", "log_json", "created",
    "updated", "finished", "next_poll", "polls",
)


def video_job_create(job: dict) -> None:
    """Insert one job row. `job` carries any subset of the columns."""
    cols = [c for c in _VIDEO_JOB_COLS if c in job]
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO video_jobs (%s) VALUES (%s)"
            % (", ".join(cols), ", ".join("?" for _ in cols)),
            [job[c] for c in cols])
        conn.commit()


def video_job_update(job_id: str, **fields) -> None:
    """Set the given columns on one job. Unknown names are refused
    loudly rather than silently ignored: a misspelled column here would
    be a job that never finishes."""
    bad = [k for k in fields if k not in _VIDEO_JOB_COLS or k == "id"]
    if bad:
        raise ValueError("video_job_update: unknown column(s) %s" % bad)
    if not fields:
        return
    conn = _connect()
    with _lock:
        conn.execute(
            "UPDATE video_jobs SET %s WHERE id = ?"
            % ", ".join("%s = ?" % k for k in fields),
            list(fields.values()) + [job_id])
        conn.commit()


def video_job_log(job_id: str, when: str, text: str) -> None:
    """Append one line to the job's timeline, atomically - two threads
    (the poller and a request) can both write, and read-modify-write
    from Python would lose one of them."""
    conn = _connect()
    with _lock:
        conn.execute(
            "UPDATE video_jobs SET log_json = json_insert(log_json, '$[#]', "
            "json_array(?, ?)), updated = ? WHERE id = ?",
            (when, text[:300], when, job_id))
        conn.commit()


def _video_row(r) -> dict:
    d = dict(r)
    try:
        d["params"] = json.loads(d.pop("params_json") or "{}")
    except ValueError:
        d["params"] = {}
    try:
        d["log"] = json.loads(d.pop("log_json") or "[]")
    except ValueError:
        d["log"] = []
    return d


def video_job_get(job_id: str) -> dict | None:
    conn = _connect()
    r = conn.execute("SELECT * FROM video_jobs WHERE id = ?",
                     (job_id,)).fetchone()
    return _video_row(r) if r else None


def video_jobs_for(owner_id: str, limit: int = 40) -> list[dict]:
    """This owner's jobs, newest first - the dashboard's grid."""
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM video_jobs WHERE owner_id = ? "
        "ORDER BY created DESC LIMIT ?", (owner_id, int(limit))).fetchall()
    return [_video_row(r) for r in rows]


def video_jobs_due(now_iso: str) -> list[dict]:
    """Jobs the poller should ask about: queued or running, with a
    next_poll that has passed. A row with no next_poll is one the
    submitting request is still working on (engineering the prompt,
    talking to the provider) and is left alone - the poller picking
    it up too would submit it twice."""
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM video_jobs WHERE status IN ('queued', 'running') "
        "AND next_poll IS NOT NULL AND next_poll <= ? ORDER BY created",
        (now_iso,)).fetchall()
    return [_video_row(r) for r in rows]


def video_job_by_ref(provider_ref: str) -> dict | None:
    """The job a provider knows by its own id - how a webhook, which
    carries only the provider's id, finds the row."""
    conn = _connect()
    r = conn.execute("SELECT * FROM video_jobs WHERE provider_ref = ? "
                     "ORDER BY created DESC LIMIT 1", (provider_ref,)).fetchone()
    return _video_row(r) if r else None


def video_job_delete(job_id: str, owner_id: str) -> dict | None:
    """Remove a job the owner asked to remove. -> the row that went,
    so the caller can delete its file too."""
    conn = _connect()
    with _lock:
        r = conn.execute("SELECT * FROM video_jobs WHERE id = ? AND owner_id = ?",
                         (job_id, owner_id)).fetchone()
        if not r:
            return None
        conn.execute("DELETE FROM video_jobs WHERE id = ?", (job_id,))
        conn.commit()
    return _video_row(r)


# ---------------------------------------------------------------------
# What the agents remember. See agents/__init__.py.
# ---------------------------------------------------------------------
def channel_record(provider: str, model: str, ok: bool, ttft=None,
                   total=None, tokens=None, reason: str = "",
                   created: str | None = None) -> None:
    """One reply's worth of evidence about a channel. Never raises: a
    failure to note a failure must not become a third failure."""
    try:
        conn = _connect()
        with conn:
            conn.execute(
                "INSERT INTO channel_stats (provider, model, ok, ttft, total, "
                "tokens, reason, created) VALUES (?,?,?,?,?,?,?,?)",
                (provider, model, 1 if ok else 0, ttft, total, tokens,
                 (reason or "")[:60], created or _now_iso()))
    except Exception:                          # noqa: BLE001
        pass


def channel_window(since_iso: str) -> list[dict]:
    """Every row since `since_iso`, newest first."""
    conn = _connect()
    rows = conn.execute(
        "SELECT provider, model, ok, ttft, total, tokens, reason, created "
        "FROM channel_stats WHERE created >= ? ORDER BY created DESC",
        (since_iso,)).fetchall()
    return [dict(r) for r in rows]


def channel_prune(before_iso: str) -> int:
    """Forget rows older than `before_iso`. -> how many went."""
    conn = _connect()
    with conn:
        cur = conn.execute("DELETE FROM channel_stats WHERE created < ?",
                           (before_iso,))
        return cur.rowcount


def _now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).replace(
        microsecond=0).isoformat()


def feedback_set(owner_id: str, thread_id: str, msg_index: int, vote: int,
                 note: str = "", provider: str = "", model: str = "",
                 mode: str = "", question: str = "", answer: str = "") -> None:
    """Record, or replace, one person's thumb on one reply. vote 0
    withdraws it."""
    conn = _connect()
    with conn:
        if vote == 0:
            conn.execute(
                "DELETE FROM reply_feedback WHERE owner_id=? AND thread_id=? "
                "AND msg_index=?", (owner_id, thread_id, msg_index))
            return
        conn.execute(
            "INSERT INTO reply_feedback (owner_id, thread_id, msg_index, vote, "
            "note, provider, model, mode, question, answer, created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(owner_id, thread_id, msg_index) DO UPDATE SET "
            "vote=excluded.vote, note=excluded.note, created=excluded.created",
            (owner_id, thread_id, msg_index, int(vote), (note or "")[:500],
             provider, model, mode, (question or "")[:600],
             (answer or "")[:2500], _now_iso()))


def feedback_summary(since_iso: str) -> list[dict]:
    """Thumbs per (provider, model) since `since_iso`."""
    conn = _connect()
    rows = conn.execute(
        "SELECT provider, model, "
        "SUM(CASE WHEN vote > 0 THEN 1 ELSE 0 END) AS up, "
        "SUM(CASE WHEN vote < 0 THEN 1 ELSE 0 END) AS down "
        "FROM reply_feedback WHERE created >= ? GROUP BY provider, model "
        "ORDER BY up + down DESC", (since_iso,)).fetchall()
    return [dict(r) for r in rows]


def feedback_negative(limit: int = 50) -> list[dict]:
    """The replies people disliked, newest first, with what was asked -
    the evaluator's raw material."""
    conn = _connect()
    rows = conn.execute(
        "SELECT thread_id, msg_index, note, provider, model, mode, question, "
        "answer, created FROM reply_feedback WHERE vote < 0 "
        "ORDER BY created DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def video_try_consume(owner_id: str, month: str, limit: int) -> bool:
    """Take one generation if the limit allows. -> whether it did.

    video_consume() below is atomic on its own, but the CHECK was not:
    app.py read the count, compared it to the limit, and then consumed
    - so two requests arriving together both read 1, both passed, and
    both generated, on a quota that costs money per clip. Here the
    comparison is in the statement, so only one of them can win.
    """
    if limit <= 0:
        return False
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "INSERT INTO video_quota (owner_id, month, used) VALUES (?,?,1) "
            "ON CONFLICT(owner_id, month) DO UPDATE SET used = used + 1 "
            "WHERE used < ?",
            (owner_id, month, int(limit)))
        conn.commit()
    return (cur.rowcount or 0) > 0


def video_consume(owner_id, month):
    """Record one generation. -> the new total.

    An UPSERT rather than read-modify-write: two requests arriving
    together would otherwise both read the same count and both write
    count+1, handing out a free generation to whoever raced.
    """
    conn = _connect()
    with conn:
        conn.execute(
            "INSERT INTO video_quota (owner_id, month, used) VALUES (?,?,1) "
            "ON CONFLICT(owner_id, month) DO UPDATE SET used = used + 1",
            (owner_id, month))
    return video_used(owner_id, month)


def video_refund(owner_id, month):
    """Give one back when a generation failed on the provider's side.

    Charging for a clip that never arrived is the kind of thing people
    remember, and the failure is ours to absorb - PixVerse does not bill
    us for a rejected prompt either.
    """
    conn = _connect()
    with conn:
        conn.execute(
            "UPDATE video_quota SET used = MAX(0, used - 1) "
            "WHERE owner_id=? AND month=?", (owner_id, month))


def load_memories(owner_id):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, content, created FROM memories WHERE owner_id = ? "
        "ORDER BY created ASC", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def add_memory(owner_id, memory_id, content, created):
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO memories (id, owner_id, content, created) "
            "VALUES (?, ?, ?, ?)", (memory_id, owner_id, content, created),
        )
        conn.commit()


def delete_memory(owner_id, memory_id):
    """-> True if a row belonging to owner_id was actually deleted."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "DELETE FROM memories WHERE id = ? AND owner_id = ?",
            (memory_id, owner_id),
        )
        conn.commit()
        return cur.rowcount > 0


def load_custom_instructions(owner_id):
    conn = _connect()
    row = conn.execute(
        "SELECT text FROM custom_instructions WHERE owner_id = ?",
        (owner_id,)).fetchone()
    return row["text"] if row else ""


def save_custom_instructions(owner_id, text):
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO custom_instructions (owner_id, text) VALUES (?, ?) "
            "ON CONFLICT(owner_id) DO UPDATE SET text=excluded.text",
            (owner_id, text),
        )
        conn.commit()


# ---------------------------------------------------------------- sites
def _site_row(row):
    if row is None:
        return None
    d = dict(row)
    d["plan"] = json.loads(d.pop("plan_json") or "{}")
    d["files"] = json.loads(d.pop("files_json") or "{}")
    pub = d.pop("published_json")
    d["published_files"] = json.loads(pub) if pub else None
    return d


def site_save(site_id, owner_id, thread_id, name, plan, files, now):
    """Insert a site, or replace its working copy and bump the version."""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO sites (id, owner_id, thread_id, name, plan_json, "
            "files_json, created, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, "
            "plan_json = excluded.plan_json, files_json = excluded.files_json, "
            "version = sites.version + 1, updated = excluded.updated",
            (site_id, owner_id, thread_id, name, json.dumps(plan),
             json.dumps(files), now, now))
        conn.commit()


def site_get(site_id):
    return _site_row(_connect().execute(
        "SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone())


# ---------------------------------------------------------------- workspaces
def _workspace_row(row):
    if row is None:
        return None
    d = dict(row)
    d["project"] = json.loads(d.pop("project_json") or "{}")
    return d


def workspace_create(ws_id, owner_id, title, request_text, project, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT INTO workspaces (id, owner_id, title, request, project_json, state, "
                     "created, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (ws_id, owner_id, title, request_text, json.dumps(project),
                      project.get("state", "new"), now, now))
        conn.commit()


def workspace_save(ws_id, project, now):
    conn = _connect()
    with _lock:
        conn.execute("UPDATE workspaces SET project_json = ?, state = ?, updated = ? WHERE id = ?",
                     (json.dumps(project), project.get("state", "new"), now, ws_id))
        conn.commit()


def workspace_get(ws_id):
    return _workspace_row(_connect().execute(
        "SELECT * FROM workspaces WHERE id = ?", (ws_id,)).fetchone())


def workspaces_for(owner_id, limit=50):
    rows = _connect().execute(
        "SELECT id, owner_id, title, request, state, created, updated FROM workspaces "
        "WHERE owner_id = ? ORDER BY updated DESC LIMIT ?", (owner_id, int(limit))).fetchall()
    return [dict(r) for r in rows]


def workspace_event_add(ws_id, event, now):
    conn = _connect()
    with _lock:
        cur = conn.execute("INSERT INTO workspace_events (workspace_id, data_json, created) "
                           "VALUES (?, ?, ?)", (ws_id, json.dumps(event), now))
        conn.commit()
        return cur.lastrowid


def workspace_events_after(ws_id, after_id, limit=500):
    rows = _connect().execute(
        "SELECT id, data_json FROM workspace_events WHERE workspace_id = ? AND id > ? "
        "ORDER BY id LIMIT ?", (ws_id, int(after_id), int(limit))).fetchall()
    return [dict(json.loads(r["data_json"]), id=r["id"]) for r in rows]


def workspaces_queued(limit):
    """The oldest queued workspaces first - the line runs in order."""
    if limit <= 0:
        return []
    rows = _connect().execute(
        "SELECT id, owner_id, project_json FROM workspaces WHERE state = 'queued' "
        "ORDER BY updated, id LIMIT ?", (int(limit),)).fetchall()
    return [{"id": r["id"], "owner_id": r["owner_id"],
             "queued": (json.loads(r["project_json"] or "{}").get("queued") or {})} for r in rows]


def workspace_claim(ws_id, now):
    """queued -> running, once: False when someone else claimed it first."""
    conn = _connect()
    with _lock:
        cur = conn.execute("UPDATE workspaces SET state = 'running', updated = ? "
                           "WHERE id = ? AND state = 'queued'", (now, ws_id))
        conn.commit()
        return cur.rowcount == 1


def workspace_queue_position(ws_id):
    """1 for the next in line; 0 when it is not queued."""
    row = _connect().execute("SELECT state, updated FROM workspaces WHERE id = ?", (ws_id,)).fetchone()
    if not row or row["state"] != "queued":
        return 0
    return int(_connect().execute(
        "SELECT COUNT(*) FROM workspaces WHERE state = 'queued' AND (updated < ? OR "
        "(updated = ? AND id <= ?))", (row["updated"], row["updated"], ws_id)).fetchone()[0])


def workspaces_busy_for(owner_id):
    """How many of a person's workspaces are running or waiting to."""
    return int(_connect().execute(
        "SELECT COUNT(*) FROM workspaces WHERE owner_id = ? AND state IN ('running', 'queued')",
        (owner_id,)).fetchone()[0])


def workspace_money_events():
    """Every run, charge and refund event, oldest first, with its owner -
    what the failed-run refund reads (app.py)."""
    rows = _connect().execute(
        "SELECT e.workspace_id, w.owner_id, e.data_json FROM workspace_events e "
        "JOIN workspaces w ON w.id = e.workspace_id WHERE e.data_json LIKE '%\"type\": \"charge\"%' "
        "OR e.data_json LIKE '%\"type\": \"refund\"%' OR e.data_json LIKE '%\"type\": \"run\"%' "
        "ORDER BY e.id").fetchall()
    return [(r["workspace_id"], r["owner_id"], json.loads(r["data_json"])) for r in rows]


def workspace_last_event(ws_id):
    row = _connect().execute("SELECT MAX(id) FROM workspace_events WHERE workspace_id = ?",
                             (ws_id,)).fetchone()
    return int(row[0] or 0)


def agent_usage_add(ws_id, run_id, agent, models, calls, tokens_in, tokens_out, credits, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT INTO agent_usage (workspace_id, run_id, agent, models, calls, tokens_in, "
                     "tokens_out, credits, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (ws_id, run_id, agent, models, calls, tokens_in, tokens_out, credits, now))
        conn.commit()


def agent_usage_for(ws_id):
    rows = _connect().execute(
        "SELECT * FROM agent_usage WHERE workspace_id = ? ORDER BY id", (ws_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- site domains
def _domain_row(row):
    if row is None:
        return None
    d = dict(row)
    d["info"] = json.loads(d.pop("info_json") or "{}")
    return d


def domain_get(domain):
    return _domain_row(_connect().execute(
        "SELECT * FROM site_domains WHERE domain = ?", (domain,)).fetchone())


def domain_for_site(site_id):
    return _domain_row(_connect().execute(
        "SELECT * FROM site_domains WHERE site_id = ?", (site_id,)).fetchone())


def domain_count():
    return _connect().execute("SELECT COUNT(*) FROM site_domains").fetchone()[0]


def domain_add(domain, site_id, owner_id, cf_id, status, info, now):
    """-> False when the domain is already connected to a site."""
    conn = _connect()
    with _lock:
        try:
            conn.execute(
                "INSERT INTO site_domains (domain, site_id, owner_id, cf_id, status, "
                "info_json, checked_at, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (domain, site_id, owner_id, cf_id, status, json.dumps(info), now, now))
        except sqlite3.IntegrityError:
            return False
        conn.commit()
        return True


def domain_update(domain, status, info, now):
    conn = _connect()
    with _lock:
        conn.execute("UPDATE site_domains SET status = ?, info_json = ?, checked_at = ? "
                     "WHERE domain = ?", (status, json.dumps(info), now, domain))
        conn.commit()


def domain_delete(domain):
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM site_domains WHERE domain = ?", (domain,))
        conn.commit()


# ---------------------------------------------------------------- site builds
BUILD_STATUSES = ("generating", "complete", "interrupted", "error")


def _build_row(row):
    if row is None:
        return None
    d = dict(row)
    d["files"] = json.loads(d.pop("files_json") or "{}")
    d["state"] = json.loads(d.pop("state_json") or "{}")
    return d


def build_create(build_id, user_id, thread_id, kind, prompt, files, state, now, site_id=None):
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO site_builds (id, user_id, thread_id, site_id, kind, prompt, "
            "files_json, state_json, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'generating', ?, ?)",
            (build_id, user_id, thread_id, site_id, kind, prompt or "",
             json.dumps(files or {}), json.dumps(state or {}), now, now))
        conn.commit()


_BUILD_FIELDS = {"status", "finish_reason", "error", "site_id", "continuations"}


def build_update(build_id, now, files=None, state=None, **fields):
    """Save a build's code and/or state, and any of status, finish_reason,
    error, site_id, continuations. Only what is passed is written."""
    sets, args = ["updated_at = ?"], [now]
    if files is not None:
        sets.append("files_json = ?")
        args.append(json.dumps(files))
    if state is not None:
        sets.append("state_json = ?")
        args.append(json.dumps(state))
    for key, value in fields.items():
        if key not in _BUILD_FIELDS:
            raise ValueError("unknown build field %r" % key)
        if key == "status" and value not in BUILD_STATUSES:
            raise ValueError("unknown build status %r" % value)
        sets.append("%s = ?" % key)
        args.append(value)
    conn = _connect()
    with _lock:
        conn.execute("UPDATE site_builds SET %s WHERE id = ?" % ", ".join(sets),
                     args + [build_id])
        conn.commit()


def build_claim(build_id, now):
    """Mark a stopped build as generating again, once: False when it was
    not stopped (already running, or finished) - so two Continue presses
    cannot both resume it."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "UPDATE site_builds SET status = 'generating', finish_reason = NULL, "
            "error = NULL, continuations = continuations + 1, updated_at = ? "
            "WHERE id = ? AND status IN ('interrupted', 'error')", (now, build_id))
        conn.commit()
        return cur.rowcount == 1


def build_get(build_id):
    return _build_row(_connect().execute(
        "SELECT * FROM site_builds WHERE id = ?", (build_id,)).fetchone())


def builds_for(user_id, thread_id=None, limit=50):
    """A person's builds, newest first - one conversation's when
    thread_id is given."""
    if thread_id:
        rows = _connect().execute(
            "SELECT * FROM site_builds WHERE user_id = ? AND thread_id = ? "
            "ORDER BY created_at DESC LIMIT ?", (user_id, thread_id, int(limit))).fetchall()
    else:
        rows = _connect().execute(
            "SELECT * FROM site_builds WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, int(limit))).fetchall()
    return [_build_row(r) for r in rows]


def site_by_slug(slug):
    return _site_row(_connect().execute(
        "SELECT * FROM sites WHERE slug = ? AND published_json IS NOT NULL",
        (slug,)).fetchone())


def sites_for(owner_id):
    rows = _connect().execute(
        "SELECT * FROM sites WHERE owner_id = ? ORDER BY updated DESC",
        (owner_id,)).fetchall()
    return [_site_row(r) for r in rows]


def site_publish(site_id, slug, now):
    """Point `slug` at this site's current working copy. -> False when the
    slug belongs to another site."""
    conn = _connect()
    with _lock:
        taken = conn.execute("SELECT id FROM sites WHERE slug = ? AND id != ?",
                             (slug, site_id)).fetchone()
        if taken:
            return False
        conn.execute(
            "UPDATE sites SET slug = ?, published_json = files_json, "
            "published_version = version, published_at = ? WHERE id = ?",
            (slug, now, site_id))
        conn.commit()
        return True


def site_unpublish(site_id):
    conn = _connect()
    with _lock:
        conn.execute("UPDATE sites SET published_json = NULL, published_at = NULL, "
                     "published_version = NULL, slug = NULL WHERE id = ?",
                     (site_id,))
        conn.commit()


def published_count(owner_id):
    row = _connect().execute(
        "SELECT COUNT(*) AS n FROM sites WHERE owner_id = ? "
        "AND published_json IS NOT NULL", (owner_id,)).fetchone()
    return row["n"] if row else 0


# ----------------------------------------------------------------------
# Projects - names conversations are filed under (threads.project_id)
# ----------------------------------------------------------------------
def projects_for(owner_id):
    rows = _connect().execute(
        "SELECT id, name, created FROM projects WHERE owner_id = ? "
        "ORDER BY created", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def project_get(project_id):
    row = _connect().execute(
        "SELECT id, owner_id, name, created FROM projects WHERE id = ?",
        (project_id,)).fetchone()
    return dict(row) if row else None


def project_create(project_id, owner_id, name, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT INTO projects (id, owner_id, name, created) "
                     "VALUES (?, ?, ?, ?)", (project_id, owner_id, name, now))
        conn.commit()


def project_rename(project_id, name):
    conn = _connect()
    with _lock:
        conn.execute("UPDATE projects SET name = ? WHERE id = ?",
                     (name, project_id))
        conn.commit()


def project_delete(project_id):
    """Remove a project and un-file its conversations - they are kept."""
    conn = _connect()
    with _lock:
        conn.execute("UPDATE threads SET project_id = NULL WHERE project_id = ?",
                     (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()


def reassign_projects(from_owner, to_owner):
    conn = _connect()
    with _lock:
        cur = conn.execute("UPDATE projects SET owner_id = ? WHERE owner_id = ?",
                           (to_owner, from_owner))
        conn.commit()
        return cur.rowcount


def reassign_sites(from_owner, to_owner):
    conn = _connect()
    with _lock:
        cur = conn.execute("UPDATE sites SET owner_id = ? WHERE owner_id = ?",
                           (to_owner, from_owner))
        # The builds behind them (finished or stopped) go with them, or a
        # guest who signs in mid-way could no longer continue their own.
        conn.execute("UPDATE site_builds SET user_id = ? WHERE user_id = ?",
                     (to_owner, from_owner))
        conn.execute("UPDATE site_domains SET owner_id = ? WHERE owner_id = ?",
                     (to_owner, from_owner))
        conn.execute("UPDATE workspaces SET owner_id = ? WHERE owner_id = ?",
                     (to_owner, from_owner))
        conn.commit()
        return cur.rowcount


def submission_add(site_id, form, data, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT INTO site_submissions (site_id, form, data_json, created) "
                     "VALUES (?, ?, ?, ?)", (site_id, form, json.dumps(data), now))
        conn.commit()


def submissions_for(site_id, limit=200):
    rows = _connect().execute(
        "SELECT form, data_json, created FROM site_submissions WHERE site_id = ? "
        "ORDER BY id DESC LIMIT ?", (site_id, limit)).fetchall()
    return [{"form": r["form"], "data": json.loads(r["data_json"]),
             "created": r["created"]} for r in rows]


def submission_count(site_id):
    row = _connect().execute(
        "SELECT COUNT(*) AS n FROM site_submissions WHERE site_id = ?",
        (site_id,)).fetchone()
    return row["n"] if row else 0


# ----------------------------------------------------------------------
# Skills, plugins and app connections
# ----------------------------------------------------------------------
def _skill_row(r):
    return {"id": r["id"], "slug": r["slug"], "title": r["title"],
            "description": r["description"], "instructions": r["instructions"],
            "triggers": r["triggers"], "enabled": bool(r["enabled"]),
            "created": r["created"], "updated": r["updated"]}


def skills_for(owner_id):
    rows = _connect().execute(
        "SELECT * FROM user_skills WHERE owner_id = ? ORDER BY created",
        (owner_id,)).fetchall()
    return [_skill_row(r) for r in rows]


def skill_get(owner_id, skill_id):
    r = _connect().execute(
        "SELECT * FROM user_skills WHERE owner_id = ? AND id = ?",
        (owner_id, skill_id)).fetchone()
    return _skill_row(r) if r else None


def skill_save(owner_id, skill, now):
    """Insert or update one skill. Raises sqlite3.IntegrityError when the
    slug is already used by another of this owner's skills."""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO user_skills (id, owner_id, slug, title, description, "
            "instructions, triggers, enabled, created, updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET slug = excluded.slug, "
            "title = excluded.title, description = excluded.description, "
            "instructions = excluded.instructions, triggers = excluded.triggers, "
            "enabled = excluded.enabled, updated = excluded.updated",
            (skill["id"], owner_id, skill["slug"], skill["title"],
             skill.get("description", ""), skill.get("instructions", ""),
             skill.get("triggers", ""), 1 if skill.get("enabled", True) else 0,
             now, now))
        conn.commit()


def skill_delete(owner_id, skill_id):
    conn = _connect()
    with _lock:
        cur = conn.execute("DELETE FROM user_skills WHERE owner_id = ? AND id = ?",
                           (owner_id, skill_id))
        conn.commit()
    return (cur.rowcount or 0) > 0


def plugins_for(owner_id):
    rows = _connect().execute(
        "SELECT plugin_id FROM user_plugins WHERE owner_id = ? ORDER BY installed",
        (owner_id,)).fetchall()
    return [r["plugin_id"] for r in rows]


def plugin_install(owner_id, plugin_id, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT OR IGNORE INTO user_plugins (owner_id, plugin_id, installed) "
                     "VALUES (?, ?, ?)", (owner_id, plugin_id, now))
        conn.commit()


def plugin_uninstall(owner_id, plugin_id):
    conn = _connect()
    with _lock:
        cur = conn.execute("DELETE FROM user_plugins WHERE owner_id = ? AND plugin_id = ?",
                           (owner_id, plugin_id))
        conn.commit()
    return (cur.rowcount or 0) > 0


def _conn_row(r, with_secret=False):
    item = {"id": r["id"], "app_id": r["app_id"], "title": r["title"],
            "url": r["url"], "status": r["status"],
            "created": r["created"], "updated": r["updated"]}
    try:
        item["auth"] = json.loads(r["auth_json"] or "{}")
    except (ValueError, TypeError):
        item["auth"] = {}
    try:
        item["tools"] = json.loads(r["tools_json"] or "[]")
    except (ValueError, TypeError):
        item["tools"] = []
    if with_secret:
        item["secret"] = r["secret"]
        item["nonce"] = r["nonce"]
        item["secret_enc"] = bool(r["secret_enc"])
    return item


def connections_for(owner_id, with_secret=False):
    rows = _connect().execute(
        "SELECT * FROM app_connections WHERE owner_id = ? ORDER BY created",
        (owner_id,)).fetchall()
    return [_conn_row(r, with_secret) for r in rows]


def connection_get(owner_id, conn_id, with_secret=False):
    r = _connect().execute(
        "SELECT * FROM app_connections WHERE owner_id = ? AND id = ?",
        (owner_id, conn_id)).fetchone()
    return _conn_row(r, with_secret) if r else None


def connection_save(owner_id, item, now):
    """Insert the connection for (owner, app), or replace it."""
    conn = _connect()
    with _lock:
        conn.execute(
            "INSERT INTO app_connections (id, owner_id, app_id, title, url, auth_json, "
            "secret, nonce, secret_enc, tools_json, status, created, updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, app_id) DO UPDATE SET title = excluded.title, "
            "url = excluded.url, auth_json = excluded.auth_json, secret = excluded.secret, "
            "nonce = excluded.nonce, secret_enc = excluded.secret_enc, "
            "tools_json = excluded.tools_json, status = excluded.status, "
            "updated = excluded.updated",
            (item["id"], owner_id, item["app_id"], item["title"], item["url"],
             json.dumps(item.get("auth") or {}), item.get("secret"), item.get("nonce"),
             1 if item.get("secret_enc") else 0, json.dumps(item.get("tools") or []),
             item.get("status", "ok"), now, now))
        conn.commit()


def connection_update(owner_id, conn_id, now, **fields):
    allowed = {"secret", "nonce", "secret_enc", "tools_json", "status"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    conn = _connect()
    with _lock:
        conn.execute(
            "UPDATE app_connections SET %s, updated = ? WHERE owner_id = ? AND id = ?"
            % ", ".join("%s = ?" % k for k in sets),
            list(sets.values()) + [now, owner_id, conn_id])
        conn.commit()


def connection_delete(owner_id, conn_id):
    conn = _connect()
    with _lock:
        cur = conn.execute("DELETE FROM app_connections WHERE owner_id = ? AND id = ?",
                           (owner_id, conn_id))
        conn.commit()
    return (cur.rowcount or 0) > 0


def app_client_get(issuer, redirect_uri):
    r = _connect().execute(
        "SELECT client_id, client_secret FROM app_clients WHERE issuer = ? AND redirect_uri = ?",
        (issuer, redirect_uri)).fetchone()
    return (r["client_id"], r["client_secret"]) if r else (None, None)


def app_client_save(issuer, redirect_uri, client_id, client_secret, now):
    conn = _connect()
    with _lock:
        conn.execute("INSERT OR REPLACE INTO app_clients (issuer, redirect_uri, client_id, "
                     "client_secret, created) VALUES (?, ?, ?, ?, ?)",
                     (issuer, redirect_uri, client_id, client_secret or "", now))
        conn.commit()


def app_client_forget(issuer, redirect_uri):
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM app_clients WHERE issuer = ? AND redirect_uri = ?",
                     (issuer, redirect_uri))
        conn.commit()


def signin_save(state, owner_id, app_id, verifier, auth, client_id, redirect, now_ts):
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM app_signins WHERE created < ?", (now_ts - 900,))
        conn.execute("INSERT INTO app_signins (state, owner_id, app_id, verifier, auth_json, "
                     "client_id, redirect, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (state, owner_id, app_id, verifier, json.dumps(auth), client_id,
                      redirect, now_ts))
        conn.commit()


def signin_take(state, now_ts):
    """The sign-in for this state, deleted as it is read (single use)."""
    conn = _connect()
    with _lock:
        r = conn.execute("SELECT * FROM app_signins WHERE state = ?", (state,)).fetchone()
        conn.execute("DELETE FROM app_signins WHERE state = ?", (state,))
        conn.commit()
    if not r or r["created"] < now_ts - 900:
        return None
    return {"owner_id": r["owner_id"], "app_id": r["app_id"], "verifier": r["verifier"],
            "auth": json.loads(r["auth_json"]), "client_id": r["client_id"],
            "redirect": r["redirect"]}


# ------------------------------------------------------------ 3D model jobs
_MODEL_JOB_COLS = ("id", "owner_id", "status", "source", "prompt", "image", "resolution",
                   "provider", "stage", "glb", "glb_bytes", "error", "quota_key",
                   "created", "updated")


def model_job_create(job):
    cols = [c for c in _MODEL_JOB_COLS if c in job]
    conn = _connect()
    with _lock:
        conn.execute("INSERT INTO model_jobs (%s) VALUES (%s)"
                     % (", ".join(cols), ", ".join("?" for _ in cols)),
                     [job[c] for c in cols])
        conn.commit()


def model_job_update(job_id, **fields):
    bad = [k for k in fields if k not in _MODEL_JOB_COLS or k == "id"]
    if bad:
        raise ValueError("unknown model_jobs columns: %s" % bad)
    if not fields:
        return
    conn = _connect()
    with _lock:
        conn.execute("UPDATE model_jobs SET %s WHERE id = ?"
                     % ", ".join("%s = ?" % k for k in fields),
                     list(fields.values()) + [job_id])
        conn.commit()


def model_job_get(job_id):
    conn = _connect()
    with _lock:
        r = conn.execute("SELECT * FROM model_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(r) if r else None


def model_jobs_for(owner_id, limit=20):
    conn = _connect()
    with _lock:
        rows = conn.execute("SELECT * FROM model_jobs WHERE owner_id = ? "
                            "ORDER BY created DESC LIMIT ?", (owner_id, limit)).fetchall()
    return [dict(r) for r in rows]


def model_jobs_unfinished():
    conn = _connect()
    with _lock:
        rows = conn.execute("SELECT * FROM model_jobs WHERE status IN ('queued', 'running')"
                            ).fetchall()
    return [dict(r) for r in rows]


def model_job_delete(job_id):
    conn = _connect()
    with _lock:
        conn.execute("DELETE FROM model_jobs WHERE id = ?", (job_id,))
        conn.commit()
