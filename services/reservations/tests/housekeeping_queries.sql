WITH latest AS (
  SELECT DISTINCT ON (v.fork_id) v.fork_id, v.version_number, v.created_at, v.canvas_data::jsonb AS canvas
  FROM cabling.fork_versions v ORDER BY v.fork_id, v.version_number DESC
), drawn AS (
  SELECT f.reservation_id, l.fork_id, l.version_number, l.created_at,
         lower(n->'data'->'device'->>'id') AS device_id
  FROM latest l
  JOIN cabling.reservation_fork f ON f.id = l.fork_id AND f.status = 'ACTIVE'
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(l.canvas->'nodes') = 'array' THEN l.canvas->'nodes' ELSE '[]'::jsonb END) n
  WHERE n->'data'->'device'->>'id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
)
SELECT DISTINCT d.reservation_id, d.device_id, d.version_number AS saved_in_version, d.created_at AS saved_at,
       (SELECT count(*) FROM cabling.fork_connections c WHERE c.fork_id = d.fork_id
          AND d.device_id::uuid IN (c.device_a_id, c.device_b_id)) AS wires,
       (SELECT count(*) FROM cabling.fork_l3_routes l3 WHERE l3.fork_id = d.fork_id
          AND l3.device_id = d.device_id::uuid) AS routes
FROM drawn d
JOIN reservations.reservations r ON r.id = d.reservation_id AND r.status = 'ACTIVE'
WHERE NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m
                  WHERE m.reservation_id = d.reservation_id AND m.device_id = d.device_id::uuid)
  AND NOT coalesce(r.pending_fork_prune_device_ids::jsonb ? d.device_id, false)
ORDER BY 1, 2;

WITH latest AS (
  SELECT DISTINCT ON (v.fork_id) v.fork_id, v.canvas_data::jsonb AS canvas
  FROM cabling.fork_versions v ORDER BY v.fork_id, v.version_number DESC
), gone AS (
  SELECT DISTINCT f.reservation_id, lower(n->'data'->'device'->>'id') AS device_id
  FROM latest l
  JOIN cabling.reservation_fork f ON f.id = l.fork_id AND f.status = 'ACTIVE'
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(l.canvas->'nodes') = 'array' THEN l.canvas->'nodes' ELSE '[]'::jsonb END) n
  WHERE n->'data'->'device'->>'id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
    AND NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m WHERE m.reservation_id = f.reservation_id
                    AND m.device_id = (n->'data'->'device'->>'id')::uuid)
), owed AS (
  SELECT r.id, (SELECT json_agg(DISTINCT x ORDER BY x) FROM (
      SELECT device_id AS x FROM gone s WHERE s.reservation_id = r.id
      UNION SELECT jsonb_array_elements_text(CASE WHEN jsonb_typeof(r.pending_fork_prune_device_ids::jsonb) = 'array'
                   THEN r.pending_fork_prune_device_ids::jsonb ELSE '[]'::jsonb END)) u) AS ids
  FROM reservations.reservations r
  WHERE r.status = 'ACTIVE' AND EXISTS (SELECT 1 FROM gone s WHERE s.reservation_id = r.id)
  FOR UPDATE OF r
)
UPDATE reservations.reservations r SET pending_fork_prune_device_ids = owed.ids
FROM owed WHERE owed.id = r.id AND r.status = 'ACTIVE'
RETURNING r.id, r.pending_fork_prune_device_ids;

SELECT r.id, r.pending_fork_prune_device_ids FROM reservations.reservations r
WHERE r.status = 'ACTIVE' AND r.pending_fork_prune_device_ids IS NOT NULL ORDER BY r.id;
