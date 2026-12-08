/**
 * The device page's notice for a device inventory answered with
 * `field_data_withheld` true (INV-DEV-19, INV-DEV-20): part of its stored field
 * data nests too deeply to answer and was left out, and execution drives no
 * such device (CFG-EXEC-17). An admin's notice says what Save does, since the
 * device page's Save on such a device always sends the field data it holds,
 * which replaces the stored value without the keys left out. Nothing renders
 * unless `withheld` is exactly true.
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
      <p>
        Part of this device&apos;s stored field data is nested too deeply to show, so those
        values are left out here.{" "}
        {canSave
          ? "No driver runs against this device until its fields are saved again."
          : "No driver runs against this device until an admin saves its fields again."}
      </p>
      {canSave && (
        <p>
          Saving this device replaces the stored field data with the values this page holds,
          so the values left out are deleted.
        </p>
      )}
    </div>
  );
}
