import { http, delay } from "msw";
import { render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ComponentType } from "react";
import { describe, expect, it } from "vitest";
import { server } from "../mocks/server";
import { createQueryClient } from "@/lib/createQueryClient";
import { LoginPage } from "@/pages/LoginPage";
import { OidcCompletePage } from "@/pages/OidcCompletePage";
import { RegisterPage } from "@/pages/RegisterPage";

// Issue #2180: the pages outside the layout show the logo file itself, in the green
// for a light background, and none of them draws a mark of its own.
const PAGES: Array<[string, ComponentType]> = [
  ["LoginPage", LoginPage],
  ["RegisterPage", RegisterPage],
  ["OidcCompletePage", OidcCompletePage],
];

describe("the HERD mark (#2180)", () => {
  it.each(PAGES)("%s shows the logo once, decorative, in the light-background green", (_, Page) => {
    server.use(
      http.post("/api/auth/oidc/exchange", async () => {
        await delay("infinite");
      }),
    );
    const { container } = render(
      <QueryClientProvider client={createQueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <Page />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const marks = [...container.querySelectorAll("img")];
    expect(marks.map((mark) => mark.getAttribute("src"))).toEqual(["/herd.svg?v=2#on-light"]);
    expect(marks[0]).toHaveAttribute("alt", "");
    expect([...container.querySelectorAll("*")].filter((el) => el.textContent?.trim() === "H")).toEqual([]);
  });
});
