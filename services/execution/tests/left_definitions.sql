SELECT a.vlan_id, s.switch_id, max(a.released_at) AS released_at
FROM execution.vlan_assignments AS a
CROSS JOIN LATERAL json_array_elements_text(a.created_switch_ids) AS s(switch_id)
WHERE a.status = 'RELEASED'
  AND (a.number_held_until IS NULL OR a.number_held_until <= now())
  AND NOT EXISTS (
    SELECT 1 FROM execution.vlan_assignments AS b
    WHERE b.vlan_id = a.vlan_id AND b.status = 'ACTIVE'
      AND (b.switch_device_ids::jsonb ? s.switch_id OR b.defined_switch_ids::jsonb ? s.switch_id))
  AND NOT EXISTS (
    SELECT 1 FROM execution.l2_port_assignments AS p
    JOIN execution.vlan_assignments AS c ON c.id = p.vlan_assignment_id
    WHERE c.vlan_id = a.vlan_id AND p.switch_device_id::text = s.switch_id
      AND p.status <> 'RELEASED')
  AND NOT EXISTS (
    SELECT 1 FROM execution.execution_runs AS d
    WHERE d.device_id::text = s.switch_id AND d.action = 'delete_vlan' AND d.status = 'SUCCESS'
      AND d.input_params->>'dry_run' IS DISTINCT FROM 'true'
      AND d.input_params->'method_kwargs'->>'vlan_id' = a.vlan_id::text
      AND d.created_at > a.released_at)
GROUP BY a.vlan_id, s.switch_id
ORDER BY s.switch_id, a.vlan_id;
