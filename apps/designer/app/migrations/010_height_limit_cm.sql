-- Replace the former default, preserving explicitly configured centimetre limits.
UPDATE designer_settings
SET config = json_set(
        json_remove(config, '$.max_height_increase_percent'),
        '$.max_height_increase_cm',
        coalesce(nullif(json_extract(config, '$.max_height_increase_cm'), 110), 150)
    ),
    version = version + 1
WHERE json_type(config, '$.max_height_increase_percent') IS NOT NULL;

-- Only unstarted jobs can switch policy without mixing limits across their layouts.
UPDATE designer_jobs
SET config = json_set(
        json_remove(config, '$.max_height_increase_percent'),
        '$.max_height_increase_cm',
        coalesce(nullif(json_extract(config, '$.max_height_increase_cm'), 110), 150)
    )
WHERE state = 'queued' AND generation = 0
  AND json_type(config, '$.max_height_increase_percent') IS NOT NULL;
