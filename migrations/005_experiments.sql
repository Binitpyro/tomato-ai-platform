-- A/B tests and shadow traffic. routes already has ab_split, shadow_model and shadow_rate.

-- The arm a request was given, also when a model of the other arm answered in the end. NULL: no test.
ALTER TABLE traces ADD COLUMN ab_arm text CHECK (ab_arm IN ('a', 'b'));

-- Thumbs up or down from POST /v1/feedback. The team is part of the key, so nobody can vote on, or
-- overwrite the vote of, a request of another team.
CREATE TABLE feedback (
    team_id    bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    trace_id   text NOT NULL,
    score      smallint NOT NULL CHECK (score IN (-1, 1)),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, trace_id)
);
GRANT SELECT ON feedback TO tomato_readonly;  -- the report reads with this role

-- The numbers of the real answer stand beside those of the candidate, because traces are deleted
-- after some weeks and the report should not depend on them.
ALTER TABLE shadow_results
    ADD COLUMN team_id         bigint NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    ADD COLUMN route           text NOT NULL,
    ADD COLUMN live_model      text NOT NULL,
    ADD COLUMN live_latency_ms double precision NOT NULL,
    ADD COLUMN live_cost_inr   numeric(14,6) NOT NULL,
    ADD COLUMN error_code      text;  -- why the candidate failed, or NULL
CREATE INDEX shadow_results_route ON shadow_results (team_id, route, created_at);
