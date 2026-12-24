export type TopologyType = "PHYSICAL" | "CLOUD";
export type DeviceStatus = "AVAILABLE" | "RESERVED" | "OFFLINE" | "MAINTENANCE";

// POST /inventory/devices/batch (inventory's DeviceBatchResponse).
export interface DeviceBatchResponse {
  items: Device[];
}

export interface Device {
  id: string;
  name: string;
  template_id: string;
  template_name: string | null;
  template_icon: string | null;
  template_vendor: string | null;
  template_model: string | null;
  template_part_number: string | null;
  topology_type: TopologyType;
  status: DeviceStatus;
  field_data: Record<string, unknown>;
  // True when inventory left out the top-level field_data keys of a stored value
  // nested past its depth bound (INV-DEV-19), or, for a non-admin, all of them when the
  // template does not name its fields (INV-RED-6); false for every other device.
  field_data_withheld: boolean;
  exclusive: boolean;
  driver_id: string | null;
  driver_name: string | null;
  driver_sha256: string | null;
  driver_filename: string | null;
  connection_type: string | null;
  created_at: string;
  updated_at: string;
  created_by: string | null;
  created_by_name: string | null;
  modified_by: string | null;
  modified_by_name: string | null;
  poll_interval_seconds: number | null;
  resolved_poll_interval_seconds: number | null;
  // The dynamic-request id an instance device was created for (INV-DYN-11), null
  // for every other device. The server judges booking conflicts by it; the UI does
  // not read it.
  request_id?: string | null;
}

export interface DeviceCreate {
  name: string;
  template_id: string;
  topology_type: TopologyType;
  status?: DeviceStatus;
  field_data?: Record<string, unknown>;
  poll_interval_seconds?: number | null;
}

export interface DeviceUpdate {
  name?: string;
  topology_type?: TopologyType;
  status?: DeviceStatus;
  field_data?: Record<string, unknown>;
  poll_interval_seconds?: number | null;
}

export interface DeviceFilters {
  template_id?: string;
  topology_type?: TopologyType;
  status?: DeviceStatus;
  dut_only?: boolean;
  search?: string;
}
