-- More words have to be equal now before the meaning is compared at all (signature() in
-- gateway/cache.py), so the meaning may differ a little more. Teams with a value of their own keep it.
ALTER TABLE teams ALTER cache_threshold SET DEFAULT 0.9;
UPDATE teams SET cache_threshold = 0.9 WHERE cache_threshold = 0.95::real;
