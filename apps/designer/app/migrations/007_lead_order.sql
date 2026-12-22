UPDATE designer_pipeline_routes
SET route = json_remove(route, '$.order_field')
WHERE json_type(route, '$.order_field') IS NOT NULL;

-- Only jobs never leased to a worker can safely switch directories.
UPDATE designer_jobs
SET order_number = CAST(lead_id AS TEXT),
    order_key = CAST(lead_id AS TEXT),
    route = json_remove(route, '$.order_field')
WHERE mode = 'production' AND lead_id > 0 AND state = 'queued' AND generation = 0;
