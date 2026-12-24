import apiClient, { withClientTimeout } from "./client";

/**
 * The client-side limit on the preferences read (issue #2253) and on a save of
 * them (issue #2272): the bound of the refresh and login calls. The API client has
 * no timeout of its own, so without this a request that never answers would hold
 * the user's changes with nothing said; past the limit it has failed, with the
 * notice and Retry.
 */
export const PREFERENCES_TIMEOUT_MS = 15000;

export interface Preferences {
  user_id: string;
  saved_filters: Record<string, unknown>;
  page_sizes: Record<string, number>;
  extras: Record<string, unknown>;
  updated_at: string;
}

export interface PreferencesPatch {
  saved_filters?: Record<string, unknown>;
  /**
   * For a page named here, the only fields of its `saved_filters` object the PATCH
   * changes; one the object lacks is removed. A page not named is replaced whole, which is
   * also what a service older than this field does with every page (OPS-PREF-14).
   */
  saved_filter_fields?: Record<string, string[]>;
  page_sizes?: Record<string, number>;
  extras?: Record<string, unknown>;
}

export async function getPreferences(): Promise<Preferences> {
  const resp = await withClientTimeout(PREFERENCES_TIMEOUT_MS, (signal) =>
    apiClient.get<Preferences>("/user-profile/preferences", { signal }),
  );
  return resp.data;
}

export async function patchPreferences(patch: PreferencesPatch): Promise<Preferences> {
  const resp = await withClientTimeout(PREFERENCES_TIMEOUT_MS, (signal) =>
    apiClient.patch<Preferences>("/user-profile/preferences", patch, { signal }),
  );
  return resp.data;
}

export async function resetPreferences(): Promise<Preferences> {
  const resp = await apiClient.delete<Preferences>("/user-profile/preferences");
  return resp.data;
}
