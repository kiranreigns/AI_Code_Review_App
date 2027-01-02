import { expect, test, type Page } from "@playwright/test";

const API = "http://localhost:4010";
const WEB = "http://localhost:3100";
const TOKEN = "crs_e2e_token";

async function signedIn(page: Page, token = TOKEN) {
  await page.context().addCookies([{ name: "cr_session", value: token, url: WEB }]);
}

// Next.js has its own role="alert" element (the route announcer), so look for ours by its text.
function alertWith(page: Page, text: string) {
  return page.getByRole("alert").filter({ hasText: text });
}

async function mockState(page: Page) {
  return (await page.request.get(`${API}/__state`)).json() as Promise<{
    patches: { id: number; auto_review: boolean }[];
    loggedOut: number;
    exchanged: number;
    hits: number;
    installTarget: string | null;
  }>;
}

test.beforeEach(async ({ page }) => {
  await page.request.post(`${API}/__reset`);
});

test.describe("signing in", () => {
  test("the page itself is refused before it is sent, when there is no session", async ({ request }) => {
    for (const path of ["/usage", "/repos/1", "/reviews/1"]) {
      const response = await request.get(path, { maxRedirects: 0 });
      expect(response.status(), path).toBe(307);
      expect(response.headers().location, path).toMatch(/\/login$/);
    }
  });

  test("someone without a session sees the product page at the front, and signs in for anything else", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(`${WEB}/`);
    await expect(page.getByRole("heading", { level: 1, name: /first review arrives/ })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Repositories" })).toHaveCount(0);
    await page.goto("/usage");
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByRole("link", { name: "Sign in with GitHub" })).toBeVisible();
  });

  test("the whole round trip through GitHub ends signed in, with the token out of reach of scripts", async ({ page }) => {
    await page.goto("/login");
    await page.getByRole("link", { name: "Sign in with GitHub" }).click();
    await expect(page).toHaveURL(`${WEB}/`);
    await expect(page.getByTestId("user-login")).toHaveText("alice");
    await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();

    expect(await page.evaluate(() => document.cookie)).not.toContain("cr_session");
    const cookies = await page.context().cookies();
    const session = cookies.find((c) => c.name === "cr_session");
    expect(session?.httpOnly).toBe(true);
    expect(session?.sameSite).toBe("Lax");
    // The one-time state cookie is gone once it has been used.
    expect(cookies.find((c) => c.name === "cr_oauth_state")).toBeUndefined();
    expect((await mockState(page)).exchanged).toBe(1);
  });

  test("a sign-in that didn't start in this browser is refused", async ({ page }) => {
    await page.goto("/auth/callback?code=good-code&state=not-the-state-we-gave-you");
    await expect(page).toHaveURL(/\/login\?error=state$/);
    await expect(alertWith(page, "did not start in this browser")).toBeVisible();
    expect((await page.context().cookies()).find((c) => c.name === "cr_session")).toBeUndefined();
    expect((await mockState(page)).exchanged).toBe(0);
  });

  test("a state that matches nothing in the cookie is refused even with a good code", async ({ page }) => {
    await page.context().addCookies([{ name: "cr_oauth_state", value: "x".repeat(40), url: WEB }]);
    await page.goto(`/auth/callback?code=good-code&state=${"y".repeat(40)}`);
    await expect(page).toHaveURL(/error=state/);
  });

  test("a code GitHub's server won't accept shows a message", async ({ page }) => {
    const state = "z".repeat(40);
    await page.context().addCookies([{ name: "cr_oauth_state", value: state, url: WEB }]);
    await page.goto(`/auth/callback?code=stale-code&state=${state}`);
    await expect(page).toHaveURL(/error=rejected/);
    await expect(alertWith(page, "did not accept")).toBeVisible();
  });

  test("denying access on GitHub shows a message", async ({ page }) => {
    const state = "d".repeat(40);
    await page.context().addCookies([{ name: "cr_oauth_state", value: state, url: WEB }]);
    await page.goto(`/auth/callback?error=access_denied&state=${state}`);
    await expect(page).toHaveURL(/error=denied/);
  });

  test("signing out ends the session on the API and removes the cookie", async ({ page }) => {
    await signedIn(page);
    await page.goto("/");
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    expect((await mockState(page)).loggedOut).toBe(1);
    expect((await page.context().cookies()).find((c) => c.name === "cr_session")).toBeUndefined();
    await page.goto("/usage");
    await expect(page).toHaveURL(/\/login$/);
  });

  test("a session the API no longer accepts sends the person to sign in again", async ({ page }) => {
    await signedIn(page, "crs_expired");
    await page.goto("/");
    await expect(page).toHaveURL(/\/login$/);
  });
});

test.describe("choosing repositories", () => {
  test("a new person picks an organization, chooses on GitHub, and comes back to the list", async ({ page }) => {
    await signedIn(page, "crs_new");
    await page.goto("/");
    await expect(page.getByRole("radio", { name: /alice/ })).toBeChecked();
    await page.getByRole("radio", { name: /newco/ }).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByRole("link", { name: "acme/web" })).toBeVisible();
    await expect(page).toHaveURL(`${WEB}/`);
    const state = await mockState(page);
    expect([state.installTarget, state.exchanged]).toEqual(["901", 1]);
  });

  test("adding another starts at the first account not connected yet", async ({ page }) => {
    await signedIn(page);
    await page.goto("/");
    await page.getByRole("link", { name: "Add repository" }).click();
    await expect(page.getByRole("heading", { name: "Where are your repositories?" })).toBeVisible();
    await expect(page.getByRole("radio", { name: /newco/ })).toBeChecked();
    await expect(page.getByText("Organization, already connected")).toBeVisible();
  });

  test("an organization that isn't listed can be found on GitHub", async ({ page }) => {
    await signedIn(page);
    await page.goto("/setup");
    await page.getByRole("link", { name: "Find another organization on GitHub" }).click();
    await expect(page).toHaveURL(`${WEB}/`);
    expect((await mockState(page)).installTarget).toBe("none");
  });

  test("when GitHub's page can't be opened, the person is told", async ({ page }) => {
    await signedIn(page);
    await page.goto("/auth/install?target=1");
    await expect(page).toHaveURL(/\/setup\?error=unavailable$/);
    await expect(alertWith(page, "could not be opened")).toBeVisible();
  });

  test("it needs a session", async ({ request }) => {
    for (const path of ["/setup", "/auth/install"]) {
      const response = await request.get(path, { maxRedirects: 0 });
      expect(response.headers().location, path).toMatch(/\/login$/);
    }
  });

  for (const query of ["code=someone-elses&installation_id=7&setup_action=install", "installation_id=7&setup_action=update"]) {
    test(`arriving from GitHub without our state starts a fresh sign-in: ${query}`, async ({ page }) => {
      const first = await page.request.get(`/auth/callback?${query}`, { maxRedirects: 0 });
      expect(first.headers().location).toBe(`${WEB}/auth/login`);
      expect((await mockState(page)).exchanged).toBe(0); // the code in the address was not used
      await page.goto(`/auth/callback?${query}`);
      await expect(page).toHaveURL(`${WEB}/`);
      await expect(page.getByTestId("user-login")).toHaveText("alice");
    });
  }
});

test.describe("the product page", () => {
  const HEADINGS = [/first review arrives/, "From push to verdict, without a nudge.", "Read it where you work."];

  for (const reducedMotion of ["no-preference", "reduce"] as const) {
    test(`everything is readable by the end, motion: ${reducedMotion}`, async ({ page }) => {
      const errors: string[] = [];
      page.on("pageerror", (error) => errors.push(error.message));
      page.on("console", (message) => message.type() === "error" && errors.push(message.text()));
      await page.emulateMedia({ reducedMotion });
      await page.goto("/");
      for (const name of HEADINGS) {
        const heading = page.getByRole("heading", { name });
        await heading.scrollIntoViewIfNeeded();
        await expect(heading).toBeVisible();
      }
      await page.getByRole("heading", { name: /Put a reviewer/ }).scrollIntoViewIfNeeded();
      for (const comment of await page.locator("[data-comment]").all()) await expect(comment).toHaveCSS("opacity", "1");
      // The steps are pinned and shown one at a time only when motion is welcome.
      await expect(page.locator("#how[data-pinned]")).toHaveCount(reducedMotion === "reduce" ? 0 : 1);
      if (reducedMotion === "reduce") {
        for (const panel of await page.locator("[data-panel]").all()) await expect(panel).toBeVisible();
      }
      expect(errors).toEqual([]);
    });
  }
});

test.describe("repositories", () => {
  test.beforeEach(async ({ page }) => {
    await signedIn(page);
  });

  test("lists an account's repositories and switches account", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("link", { name: "acme/web" })).toBeVisible();
    await expect(page.getByRole("link", { name: "acme/api" })).toBeVisible();
    await expect(page.getByRole("link", { name: "alice/notes" })).toHaveCount(0);

    await page.getByLabel("Account").selectOption({ label: "alice" });
    await expect(page).toHaveURL(/account=2/);
    await expect(page.getByRole("link", { name: "alice/notes" })).toBeVisible();
    await expect(page.getByRole("link", { name: "acme/web" })).toHaveCount(0);
  });

  test("an admin can turn automatic reviews off and the change sticks", async ({ page }) => {
    await page.goto("/");
    const toggle = page.getByRole("switch", { name: /acme\/web/ });
    await expect(toggle).toBeChecked();
    await toggle.click();
    await expect(toggle).not.toBeChecked();
    await expect.poll(async () => (await mockState(page)).patches).toEqual([{ id: 1, auto_review: false }]);

    await page.reload();
    await expect(page.getByRole("switch", { name: /acme\/web/ })).not.toBeChecked();
  });

  test("someone without admin rights can see the switch but not change it", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("switch", { name: /acme\/api/ })).toBeDisabled();
    await expect(page.getByRole("switch", { name: /acme\/web/ })).toBeEnabled();
  });
});

test.describe("finding your way", () => {
  test.beforeEach(async ({ page }) => {
    await signedIn(page);
  });

  test("the command menu jumps to a repository from the keyboard", async ({ page }) => {
    await page.goto("/usage");
    await expect(page.getByTestId("user-login")).toHaveText("alice");
    await page.keyboard.press("Control+k");
    const menu = page.getByRole("dialog", { name: "Jump to" });
    await expect(menu.getByRole("button", { name: "acme/api" })).toBeVisible();
    await page.keyboard.type("api");
    await expect(menu.getByRole("button")).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\/repos\/2$/);
    await expect(menu).toHaveCount(0);
  });

  test("the repository search narrows the list", async ({ page }) => {
    await page.goto("/");
    await page.getByLabel("Find a repository").fill("API");
    await expect(page.getByRole("link", { name: "acme/api" })).toBeVisible();
    await expect(page.getByRole("link", { name: "acme/web" })).toHaveCount(0);
    await page.getByLabel("Find a repository").fill("zzz");
    await expect(page.getByText("No matching repositories")).toBeVisible();
  });
});

test.describe("reviews", () => {
  test.beforeEach(async ({ page }) => {
    await signedIn(page);
  });

  test("a repository's reviews load a page at a time", async ({ page }) => {
    await page.goto("/");
    await page.getByRole("link", { name: "acme/web" }).click();
    await expect(page.getByRole("heading", { name: "acme/web" })).toBeVisible();
    await expect(page.getByRole("link", { name: /^#\d+ / })).toHaveCount(20);
    // Reviews 25 down to 6 are on the first page: the incremental one (24) and the failed one (23) are there.
    await expect(page.getByText("Incremental")).toHaveCount(1);
    await expect(page.getByText("Failed", { exact: true })).toHaveCount(1);
    await expect(page.getByRole("link", { name: /^#5 / })).toHaveCount(0);

    await page.getByRole("button", { name: "Show older reviews" }).click();
    await expect(page.getByRole("link", { name: /^#\d+ / })).toHaveCount(25);
    await expect(page.getByRole("link", { name: /^#5 / })).toBeVisible();
    await expect(page.getByRole("button", { name: "Show older reviews" })).toHaveCount(0);
  });

  test("a review shows its files and findings, and the severity filter narrows them", async ({ page }) => {
    await page.goto("/repos/1");
    await page.getByRole("link", { name: "#25 Add the export endpoint" }).click();
    await expect(page.getByRole("heading", { name: "#25 Add the export endpoint" })).toBeVisible();

    await expect(page.getByTestId("finding")).toHaveCount(3);
    await expect(page.getByText("SQL built from user input")).toBeVisible();
    await expect(page.getByText("lines 12–14")).toBeVisible();
    await expect(page.getByText("whole file")).toBeVisible();
    await expect(page.locator("pre code")).toContainText("cur.execute");
    await expect(page.getByText("The file is too large to review.")).toBeVisible();
    await expect(page.getByRole("link", { name: "View on GitHub" })).toHaveAttribute(
      "href",
      "https://github.com/acme/web/pull/25#pullrequestreview-25",
    );

    await page.getByRole("button", { name: "critical" }).click();
    await expect(page.getByTestId("finding")).toHaveCount(1);
    await expect(page.getByText("All rows are loaded at once")).toHaveCount(0);
    await page.getByRole("button", { name: "all" }).click();
    await expect(page.getByTestId("finding")).toHaveCount(3);
  });

  test("model text is shown as text, not as markup", async ({ page }) => {
    await page.goto("/reviews/25");
    // The body has `table` in backticks. It must appear literally.
    await expect(page.getByText("The `table` parameter goes straight into the query.")).toBeVisible();
    await expect(page.locator("main code", { hasText: "table" })).toHaveCount(0);
  });

  test("a review that doesn't exist for this person shows an error, not a blank page", async ({ page }) => {
    await page.goto("/reviews/999");
    await expect(alertWith(page, "Not found")).toBeVisible();
  });
});

test.describe("usage", () => {
  test("shows counts for the account and follows the period", async ({ page }) => {
    await signedIn(page);
    await page.goto("/usage");
    await expect(page.getByTestId("tile-reviews")).toHaveText("30");
    await expect(page.getByTestId("tile-files-reviewed")).toHaveText("60");
    await expect(page.getByTestId("tile-findings")).toHaveText("10");

    await page.getByLabel("Period").selectOption("7");
    await expect(page.getByTestId("tile-reviews")).toHaveText("7");
  });
});

test.describe("the API proxy", () => {
  test("refuses requests without a session, without asking the API at all", async ({ request, page }) => {
    const response = await request.get("/api/accounts");
    expect(response.status()).toBe(401);
    expect((await mockState(page)).hits).toBe(0);
  });

  test("only ordinary ids are passed on, however the path is written", async ({ request }) => {
    const headers = { cookie: `cr_session=${TOKEN}` };
    for (const id of ["abc", "0", "01", "1abc", "99999999999", "1%2F..%2F..%2Fauth%2Flogout", "1%2Freviews", "-1"]) {
      expect((await request.get(`/api/reviews/${id}`, { headers })).status(), id).toBe(404);
    }
    expect((await request.get("/api/reviews/25", { headers })).status()).toBe(200);
  });

  test("only passes on the routes the dashboard uses", async ({ request }) => {
    const headers = { cookie: `cr_session=${TOKEN}` };
    for (const path of ["/api/auth/logout", "/api/changesets", "/api/webhooks/github", "/api/repositories/1/../../auth/logout", "/api/accounts/1/x"]) {
      expect((await request.get(path, { headers })).status(), path).toBe(404);
    }
    expect((await request.get("/api/me", { headers })).status()).toBe(200);
  });

  test("refuses methods a route doesn't take", async ({ request }) => {
    const headers = { cookie: `cr_session=${TOKEN}` };
    expect((await request.patch("/api/accounts", { headers, data: {} })).status()).toBe(405);
    expect((await request.patch("/api/reviews/1", { headers, data: {} })).status()).toBe(405);
  });

  test("refuses a change that another site started", async ({ request }) => {
    const response = await request.patch("/api/repositories/1", {
      headers: { cookie: `cr_session=${TOKEN}`, origin: "https://evil.example" },
      data: { auto_review: false },
    });
    expect(response.status()).toBe(403);
    expect((await (await request.get(`${API}/__state`)).json()).patches).toEqual([]);
  });

  test("never sends the session token to the page", async ({ request }) => {
    const response = await request.get("/api/me", { headers: { cookie: `cr_session=${TOKEN}` } });
    expect(JSON.stringify(response.headers()) + (await response.text())).not.toContain(TOKEN);
  });
});
