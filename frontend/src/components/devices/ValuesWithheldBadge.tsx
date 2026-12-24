/**
 * The marker of a row answered with part of a stored value withheld: inventory's
 * `field_data_withheld` (INV-DEV-19, INV-PORT-12), whose field data leaves out values
 * nested too deeply to show or, for a role other than admin, every value when the
 * template does not name its fields (INV-RED-6), and reservations' `purpose_suggestion_withheld`
 * (RES-PURPOSE-17), whose AI suggestion does the same. The device list puts it beside
 * a device's name, the device page's port table beside a port's fields, and the
 * purpose review page and the reservation detail beside a suggestion.
 */
export function ValuesWithheldBadge() {
  return (
    <span className="ml-2 text-xs font-medium px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">
      Values withheld
    </span>
  );
}
