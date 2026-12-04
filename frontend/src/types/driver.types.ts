export type ConnectionType =
  | "Management"
  | "Layer 1 Switch"
  | "Layer 2 Switch"
  | "Layer 3 Switch"
  | "Hypervisor";

export interface DriverPackageInfo {
  id: string;
  name: string;
  description: string | null;
  connection_type: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  uploaded_by: string;
  supports_dry_run: boolean;
  supports_vrf: boolean;
  created_at: string;
  updated_at: string;
  modified_by: string | null;
}

export interface DriverUpdate {
  name?: string;
  description?: string;
  connection_type?: string;
}
