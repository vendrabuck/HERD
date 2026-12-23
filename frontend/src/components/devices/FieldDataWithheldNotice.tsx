/**
 * The device page's notice for a device inventory answered with
 * `field_data_withheld` true (INV-DEV-19, INV-DEV-20): stored field values were
 * left out of the answer. For an admin the one cause is a value nested too deeply
 * to answer, and execution drives no such device (CFG-EXEC-17). An admin's notice
 * says what Save does, since the device page's Save on such a device always sends
 * the field data it holds, which replaces the stored value without the keys left
 * out. For any other role the cause may also be a template that does not name its
 * fields (INV-RED-6), and the answer does not say which, so that notice claims
 * neither. Nothing renders unless `withheld` is exactly true.
 */
export function FieldDataWithheldNotice({
  withheld,
  canSave,
}: {
  withheld: unknown;
  canSave: boolean;
}) {
  if (withheld !== true) return null;
  return (
    <div
      role="status"
      data-testid="field-data-withheld-notice"
      className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 space-y-1"
    >
      <p className="font-medium">Some stored field values are not shown</p>
      {canSave ? (
        <>
          <p>
            Part of this device&apos;s stored field data is nested too deeply to show, so those
            values are left out here. No driver runs against this device until its fields are
            saved again.
          </p>
          <p>
            Saving this device replaces the stored field data with the values this page holds,
            so the values left out are deleted.
          </p>
        </>
      ) : (
        <p>
          Some of this device&apos;s stored field values cannot be shown, so they are left out
          here. Ask an admin to check the device and its template.
        </p>
      )}
    </div>
  );
}
