import { create } from "zustand";

interface ConfigState {
  configToken: string | null;
  // Whether this session's password is one a person chose, as the config service
  // answered it with the token; null when that is not known, as after a reload.
  passwordChanged: boolean | null;
  setConfigToken: (token: string, passwordChanged?: boolean | null) => void;
  requirePasswordChange: () => void;
  clearConfigToken: () => void;
}

export const useConfigStore = create<ConfigState>((set) => ({
  configToken: sessionStorage.getItem("config_token"),
  passwordChanged: null,
  setConfigToken: (token, passwordChanged = null) => {
    sessionStorage.setItem("config_token", token);
    set({ configToken: token, passwordChanged });
  },
  requirePasswordChange: () => set({ passwordChanged: false }),
  clearConfigToken: () => {
    sessionStorage.removeItem("config_token");
    set({ configToken: null, passwordChanged: null });
  },
}));
