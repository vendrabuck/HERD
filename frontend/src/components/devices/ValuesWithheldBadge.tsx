/**
 * The marker of a row inventory answered with `field_data_withheld` true (INV-DEV-19,
 * INV-PORT-12): its field data leaves out values nested too deeply to show. The
 * device list puts it beside a device's name, the device page's port table beside a
 * port's fields.
 */
export function ValuesWithheldBadge() {
  return (
    <span className="ml-2 text-xs font-medium px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">
      Values withheld
    </span>
  );
}
