import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import path from "path";
import { readFileSync } from "fs";
import { bundleBudgetPlugin } from "./tooling/bundleBudget.ts";

// Read straight from package.json rather than hardcoding, so a release bump
// (which touches only the pyprojects and package.json per issue #846) needs
// no edit here. VITE_HERD_BUILD/VITE_HERD_BUILD_DATE are supplied by the
// Docker build args wired elsewhere (issue #846 lane 2); a bare `npm run
// build` outside that plumbing leaves them unset, and both fall back to a
// value that still renders sensibly (see src/lib/appVersion.ts).
const pkg = JSON.parse(readFileSync(path.resolve(__dirname, "package.json"), "utf-8")) as {
  version: string;
};

export default defineConfig({
  // bundleBudgetPlugin fails `vite build` when the initial load holds a
  // module that must load lazily or is over its budget, or a chunk is over
  // Vite's default 500 kB warning limit (issue #1340); it does not run under
  // the dev server or vitest.
  plugins: [react(), bundleBudgetPlugin()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  define: {
    __APP_VERSION__: JSON.stringify(pkg.version),
    __APP_BUILD__: JSON.stringify(process.env.VITE_HERD_BUILD || "dev"),
    __APP_BUILD_DATE__: JSON.stringify(process.env.VITE_HERD_BUILD_DATE || ""),
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://localhost",
        changeOrigin: true,
      },
    },
  },
  build: {
    rolldownOptions: {
      output: {
        // Issue #1340: two chunks of library code only, so a release that
        // changes app code alone usually leaves them cached (a chunk's hash
        // follows its content, which also lists the exports the app uses).
        // `vendor` is what every page needs (React, the router,
        // zustand) and loads with the entry; `xyflow` is React Flow and its
        // d3 helpers, loaded only with the topology editor. zustand sits in
        // `vendor` because a group takes its modules' dependencies with it:
        // left out, it followed @xyflow/react into `xyflow` and pulled that
        // chunk into the entry's static imports, which the bundle budget
        // refuses.
        codeSplitting: {
          groups: [
            {
              name: "vendor",
              test: /[\\/]node_modules[\\/](react|react-dom|scheduler|react-router|react-router-dom|zustand)[\\/]/,
            },
            { name: "xyflow", test: /[\\/]node_modules[\\/](@xyflow|d3-[^\\/]+|classcat)[\\/]/ },
          ],
        },
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    coverage: {
      provider: "v8",
      include: ["src/**/*.{ts,tsx}"],
      exclude: [
        "src/**/*.test.{ts,tsx}",
        "src/test/**",
        "src/**/*.d.ts",
        "src/**/*.types.ts",
        "src/main.tsx",
        "src/vite-env.d.ts",
      ],
      reporter: ["text", "json-summary", "html"],
    },
  },
});
