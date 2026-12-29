SELECT d.id, d.name, (SELECT max(coalesce(r.ended_at, r.end_time)) FROM reservations.reservation_devices m
                      JOIN reservations.reservations r ON r.id = m.reservation_id
                      WHERE m.device_id = d.id AND r.status IN ('COMPLETED', 'CANCELLED', 'FAILED')) AS last_ended_at
FROM inventory.devices d JOIN inventory.device_templates t ON t.id = d.template_id
WHERE d.status = 'RESERVED' AND t.exclusive
  AND NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m
                  JOIN reservations.reservations r ON r.id = m.reservation_id
                  WHERE m.device_id = d.id AND r.status IN ('PENDING_PROVISION', 'ACTIVE'))
  AND NOT EXISTS (SELECT 1 FROM reservations.owed_releases o WHERE o.device_id = d.id)
ORDER BY d.name;
