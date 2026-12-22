-- What a provider lets us do for free, so the router can plan instead of running into 429s.
ALTER TABLE models
    ADD COLUMN rpm_limit   int CHECK (rpm_limit > 0),  -- NULL means no known limit
    ADD COLUMN rpd_limit   int CHECK (rpd_limit > 0),
    -- Tried only when nothing else is left. Without this, a free local model would always win
    -- the 'cheapest' policy although it is the weakest one.
    ADD COLUMN last_resort boolean NOT NULL DEFAULT false;
