export interface Port {
  id: string;
  name: string;
  device_id: string;
  template_id: string;
  template_name: string | null;
  template_icon: string | null;
  exclusive: boolean;
  field_data: Record<string, unknown>;
  /** True when the stored field_data nests too deeply to answer and `field_data`
   * leaves out the values that make it so (INV-PORT-12), or, for a non-admin, when the
   * port's template does not name its fields and every value is left out (INV-RED-6). */
  field_data_withheld: boolean;
  created_at: string;
  updated_at: string;
}

export interface PortCreate {
  name: string;
  template_id: string;
  field_data: Record<string, unknown>;
}

export interface PortUpdate {
  name?: string;
  field_data?: Record<string, unknown>;
}

export interface BulkPortCreate {
  name_prefix: string;
  starting_index: number;
  instances: number;
  template_id: string;
  field_data: Record<string, unknown>;
}
