-- First schema of the platform. common/db.py runs this file once, inside one transaction.
--
-- House rules:
--   * Money is numeric(14,6) INR, because floats drift when thousands of tiny costs are summed.
--   * A child row goes away with its parent (ON DELETE CASCADE), so deleting a team just works.
--   * Postgres does not index foreign keys by itself. Where a UNIQUE or PRIMARY KEY already starts
--     with the foreign key column, that index is enough; otherwise there is a CREATE INDEX below.
--   * Model names stored in other tables are plain text: a foreign key cannot check array items,
--     and old results must survive a model leaving the catalog.

CREATE EXTENSION IF NOT EXISTS vector;


-- Teams and keys -----------------------------------------------------------------------------

CREATE TABLE teams (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                text NOT NULL UNIQUE,
    -- The daily spend cap treats teams made by the public test hook differently.
    kind                text NOT NULL DEFAULT 'normal' CHECK (kind IN ('normal', 'hook', 'eval')),
    routing_policy      text NOT NULL DEFAULT 'cheapest'
                        CHECK (routing_policy IN ('cheapest', 'fastest', 'best')),
    -- For both budgets NULL means no cap and 0 means block everything.
    budget_inr_month    numeric(14,6) CHECK (budget_inr_month >= 0),
    budget_tokens_month bigint CHECK (budget_tokens_month >= 0),
    blocked_topics      text[] NOT NULL DEFAULT '{}',
    cache_enabled       boolean NOT NULL DEFAULT true,
    cache_threshold     real NOT NULL DEFAULT 0.95 CHECK (cache_threshold BETWEEN 0 AND 1),
    cache_ttl_s         int NOT NULL DEFAULT 3600,
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    -- sha256 hex of the key. The key itself is shown once at creation and never stored.
    key_hash   text NOT NULL UNIQUE,
    prefix     text NOT NULL,  -- first characters of the key, so people can tell keys apart
    rpm        int NOT NULL CHECK (rpm >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX api_keys_team ON api_keys (team_id);


-- Models and routes --------------------------------------------------------------------------

CREATE TABLE models (
    id                   text PRIMARY KEY,  -- for example groq/some-model
    provider             text NOT NULL,
    provider_model       text NOT NULL,
    inr_per_1m_in        numeric(14,6) NOT NULL,
    inr_per_1m_out       numeric(14,6) NOT NULL,
    -- Never NULL, because ORDER BY quality_score DESC would put NULLs first.
    quality_score        real NOT NULL DEFAULT 0,
    supports_tools       boolean NOT NULL DEFAULT false,
    supports_json        boolean NOT NULL DEFAULT false,
    context_tokens       int NOT NULL,
    -- Per model, so a slow model does not look like a broken provider.
    first_byte_timeout_s real NOT NULL DEFAULT 10,
    enabled              boolean NOT NULL DEFAULT true,
    UNIQUE (provider, provider_model)
);

CREATE TABLE routes (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id          bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name             text NOT NULL,
    policy           text NOT NULL DEFAULT 'cheapest'
                     CHECK (policy IN ('cheapest', 'fastest', 'best')),
    candidate_models text[] NOT NULL,
    shadow_model     text,
    -- Share of requests that are also sent to shadow_model: 0 is off, 1 is all of them.
    shadow_rate      real NOT NULL DEFAULT 0 CHECK (shadow_rate BETWEEN 0 AND 1),
    ab_split         jsonb,
    UNIQUE (team_id, name)
);


-- Prompt registry ----------------------------------------------------------------------------

CREATE TABLE prompts (
    id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name    text NOT NULL,
    UNIQUE (team_id, name)
);

CREATE TABLE prompt_versions (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prompt_id     bigint NOT NULL REFERENCES prompts (id) ON DELETE CASCADE,
    version       int NOT NULL,
    template      text NOT NULL,
    variables     jsonb NOT NULL DEFAULT '{}',  -- JSON schema of the template's variables
    default_model text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (prompt_id, version),
    -- id is unique on its own; this pair exists only as the target of the prompt_labels key.
    UNIQUE (prompt_id, id)
);

-- Promoting a version means moving its label, so going live is one UPDATE and no deploy.
CREATE TABLE prompt_labels (
    prompt_id  bigint NOT NULL,
    label      text NOT NULL CHECK (label IN ('production', 'staging')),
    version_id bigint NOT NULL,
    PRIMARY KEY (prompt_id, label),
    -- Both columns together, so a label can only point at a version of the same prompt.
    FOREIGN KEY (prompt_id, version_id) REFERENCES prompt_versions (prompt_id, id) ON DELETE CASCADE
);


-- Evals --------------------------------------------------------------------------------------

CREATE TABLE datasets (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE  -- the eval API picks a dataset by name
);

CREATE TABLE dataset_items (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id bigint NOT NULL REFERENCES datasets (id) ON DELETE CASCADE,
    variables  jsonb NOT NULL,
    expected   jsonb NOT NULL
);
CREATE INDEX dataset_items_dataset ON dataset_items (dataset_id);

CREATE TABLE eval_runs (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id         bigint NOT NULL REFERENCES datasets (id) ON DELETE CASCADE,
    prompt_version_ids bigint[] NOT NULL,
    models             text[] NOT NULL,
    status             text NOT NULL DEFAULT 'queued'
                       CHECK (status IN ('queued', 'running', 'done', 'failed')),
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz
);
CREATE INDEX eval_runs_dataset ON eval_runs (dataset_id);

CREATE TABLE eval_results (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES eval_runs (id) ON DELETE CASCADE,
    item_id    bigint NOT NULL REFERENCES dataset_items (id) ON DELETE CASCADE,
    version_id bigint NOT NULL REFERENCES prompt_versions (id) ON DELETE CASCADE,
    model      text NOT NULL,
    -- These four may be NULL when the call failed; error then says why.
    output     jsonb,
    score      real,
    latency_ms double precision,
    cost_inr   numeric(14,6),
    error      text,
    -- The job queue delivers at least once, so a repeated job must not add a second result.
    UNIQUE (run_id, item_id, version_id, model)
);
CREATE INDEX eval_results_item ON eval_results (item_id);
CREATE INDEX eval_results_version ON eval_results (version_id);


-- Semantic cache -----------------------------------------------------------------------------

CREATE TABLE cache_entries (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id      bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    exact_hash   text NOT NULL,  -- the whole request
    context_hash text NOT NULL,  -- everything except the last user message
    -- Numbers and ids in the last user message. Use '' for none, because NULL never equals NULL.
    entity_sig   text NOT NULL,
    embedding    vector(384),    -- NULL when the entry may only be served as an exact match
    response     jsonb NOT NULL,
    cost_inr     numeric(14,6) NOT NULL DEFAULT 0,  -- what one hit saves
    -- Set when the request used a stored prompt; promoting that prompt deletes these entries.
    prompt_id    bigint REFERENCES prompts (id) ON DELETE CASCADE,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL
);
-- No HNSW index on embedding, on purpose. An HNSW scan picks its nearest rows first and applies
-- the WHERE filters afterwards, so neighbours from other teams could crowd out a valid match.
-- Each (team_id, context_hash, entity_sig) group is tiny, so Postgres finds it with the b-tree
-- and compares every embedding in it, which is exact as well as fast.
CREATE INDEX cache_entries_exact ON cache_entries (team_id, exact_hash);
CREATE INDEX cache_entries_semantic ON cache_entries (team_id, context_hash, entity_sig);
CREATE INDEX cache_entries_expiry ON cache_entries (expires_at);
CREATE INDEX cache_entries_prompt ON cache_entries (prompt_id);


-- Traces -------------------------------------------------------------------------------------

-- One row per request, one partition per Indian day: old days are dropped whole, not row by row.
-- No foreign keys: inserts stay cheap, and history outlives a deleted team.
CREATE TABLE traces (
    trace_id         text NOT NULL,
    started_at       timestamptz NOT NULL,
    session_id       text,
    team_id          bigint,
    key_id           bigint,
    route            text,
    requested_model  text,
    provider         text,
    model            text,
    attempts         jsonb NOT NULL DEFAULT '[]',
    fallback         boolean NOT NULL DEFAULT false,
    cache_hit        boolean NOT NULL DEFAULT false,
    prompt_version   text,
    tokens_in        int NOT NULL DEFAULT 0,
    tokens_out       int NOT NULL DEFAULT 0,
    -- True when the provider sent no usage and the gateway counted the tokens itself.
    usage_estimated  boolean NOT NULL DEFAULT false,
    cost_inr         numeric(14,6) NOT NULL DEFAULT 0,
    saved_inr        numeric(14,6) NOT NULL DEFAULT 0,
    latency_ms       double precision NOT NULL,
    ttfb_ms          double precision,
    overhead_ms      double precision,
    status           text NOT NULL CHECK (status IN ('ok', 'error', 'partial')),
    http_status      int,
    error_code       text,
    repair_attempted boolean NOT NULL DEFAULT false,
    redacted_preview text,
    -- Postgres requires the partition key in every unique constraint, so trace_id alone cannot be
    -- the key. A replayed event carries the same started_at, so it still conflicts with itself.
    PRIMARY KEY (trace_id, started_at)
) PARTITION BY RANGE (started_at);
CREATE INDEX traces_team ON traces (team_id, started_at);
CREATE INDEX traces_started ON traces (started_at);
CREATE INDEX traces_session ON traces (session_id, started_at) WHERE session_id IS NOT NULL;

-- Create the partition for one Indian day. Safe to call again.
CREATE FUNCTION create_trace_partition(day date) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    -- IF NOT EXISTS alone is not enough: two callers can both see "missing" and one then fails.
    PERFORM pg_advisory_xact_lock(hashtext('create_trace_partition'));
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS %I PARTITION OF traces FOR VALUES FROM (%L) TO (%L)',
        'traces_' || to_char(day, 'YYYYMMDD'),
        -- The offset is written out, so the session timezone cannot move the bounds.
        to_char(day, 'YYYY-MM-DD') || ' 00:00:00+05:30',
        to_char(day + 1, 'YYYY-MM-DD') || ' 00:00:00+05:30'
    );
END
$$;

-- Create today's partition (in India) and the next days_ahead ones.
-- There is no default partition: a row waiting in it would block creating that day's real one.
CREATE FUNCTION ensure_trace_partitions(days_ahead int) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    today date := (now() AT TIME ZONE 'Asia/Kolkata')::date;
BEGIN
    FOR i IN 0..days_ahead LOOP
        PERFORM create_trace_partition(today + i);
    END LOOP;
END
$$;

-- What a second model answered for the same request. No foreign key, for the same reason as above.
CREATE TABLE shadow_results (
    trace_id        text NOT NULL,
    candidate_model text NOT NULL,
    latency_ms      double precision,
    cost_inr        numeric(14,6),
    similarity      real,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trace_id, candidate_model)
);


-- Read-only role for the dashboard and the MCP server ----------------------------------------

-- Roles belong to the whole server, not to one database, so another database may have made it.
-- It cannot log in until common/db.py gives it a password.
DO $$
BEGIN
    CREATE ROLE tomato_readonly NOLOGIN;
    -- A second safety net only: a session can switch this off, so the grants are what protects us.
    ALTER ROLE tomato_readonly SET default_transaction_read_only = on;
EXCEPTION
    -- unique_violation is what the loser sees when two databases create the role at once.
    WHEN duplicate_object OR unique_violation THEN NULL;
END
$$;

-- An allow list, so a table added later stays private until someone grants it.
-- Left out: api_keys (key hashes), cache_entries (customer answers) and schema_migrations.
-- Trace partitions need no grant of their own, because reads go through the parent table.
GRANT SELECT ON
    teams, models, routes,
    prompts, prompt_versions, prompt_labels,
    datasets, dataset_items, eval_runs, eval_results,
    traces, shadow_results
TO tomato_readonly;
