ALTER TABLE models
    -- Whether models.toml has this model. `enabled` belongs to the admin alone: when a deploy used it
    -- too, going back one version and forward again left the newer models switched off for good.
    ADD COLUMN listed          boolean NOT NULL DEFAULT true,
    ADD COLUMN supports_images boolean NOT NULL DEFAULT false,
    -- Giving a model a new id would break this rule, because the old row stays for the old traces.
    -- Every service writes the catalog at start, so none of them would come up.
    DROP CONSTRAINT models_provider_provider_model_key;
