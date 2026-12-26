import { expect, test, type Page } from "@playwright/test";

const apiOrigin = "http://127.0.0.1:8789";
const apiPrefix = "/api/v1/workflows/";
let fixtures: Record<string, Record<string, string>>;

async function signInAs(page: Page, role: string): Promise<void> {
  const response = await page.context().request.get(`${apiOrigin}/__phase7e__/session/${role}`);
  expect(response.ok()).toBeTruthy();
}

async function openWorkflow(page: Page, workflowId: string): Promise<void> {
  await page.goto(`/#workflow/${workflowId}`);
  await expect(page.getByRole("heading", { name: /sp[a-f0-9]{12}/i })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Human package review" })).toBeVisible();
}

async function csrfToken(page: Page): Promise<string> {
  return page.evaluate(async () => {
    const response = await fetch("/api/v1/auth/me");
    const body = await response.json();
    return body.csrf_token as string;
  });
}

async function directDecision(
  page: Page,
  workflow: Record<string, string>,
  decision: "approved" | "rejected",
  reason?: string,
): Promise<{ status: number; body: Record<string, unknown> }> {
  const token = await csrfToken(page);
  return page.evaluate(async ({ workflow, decision, reason, token }) => {
    const response = await fetch(`/api/v1/workflows/${workflow.workflow_id}/review-decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify({
        decision,
        confirm: true,
        artifact_checksum: workflow.artifact_checksum,
        report_checksum: workflow.report_checksum,
        evidence_fingerprint: workflow.evidence_fingerprint,
        ...(decision === "rejected" ? { reason } : {}),
      }),
    });
    return { status: response.status, body: await response.json() };
  }, { workflow, decision, reason, token });
}

test.beforeAll(async ({ request, browser }) => {
  const response = await request.get(`${apiOrigin}/__phase7e__/fixtures`);
  expect(response.ok()).toBeTruthy();
  fixtures = await response.json();
  console.log(`Phase 7E browser: Microsoft Edge ${browser.version()}`);
});

test("Approver opens History and inspects the exact saved package and evidence", async ({ page }) => {
  await signInAs(page, "approver");
  await page.goto("/#workflows");
  await expect(page.getByRole("heading", { name: "Migration history" })).toBeVisible();
  const row = page.locator(".workflow-card").filter({ hasText: fixtures.approve.migration_id });
  await row.getByRole("button", { name: /View workflow/ }).click();
  await expect(page).toHaveURL(new RegExp(`#workflow/${fixtures.approve.workflow_id}$`));

  await expect(page.getByText("Add a nullable text column called nickname to users.")).toBeVisible();
  await expect(page.getByText("Verified saved artifact")).toBeVisible();
  await expect(page.getByText(fixtures.approve.artifact_checksum, { exact: true })).toBeVisible();
  await expect(page.getByText(fixtures.approve.report_checksum, { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Risk assessment and policy findings" })).toBeVisible();
  await expect(page.getByText("passed", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Migration downgrade evidence" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Snapshot and recovery evidence" })).toBeVisible();
  await expect(page.getByText(/not a live database recheck/i)).toBeVisible();
  await expect(page.getByRole("heading", { name: "Review decision and audit history" })).toBeVisible();

  const sqlBlocks = page.locator("pre.sql-package");
  await expect(sqlBlocks.nth(0)).toHaveText(fixtures.approve.upgrade_sql);
  await expect(sqlBlocks.nth(1)).toHaveText(fixtures.approve.downgrade_sql);
  await expect(page.getByRole("button", { name: /execute|apply/i })).toHaveCount(0);
});

test("Approver approves, audit persists, duplicate and conflicting decisions are rejected after refresh", async ({ page }) => {
  await signInAs(page, "approver");
  const network: string[] = [];
  page.on("request", (request) => network.push(request.url()));
  await openWorkflow(page, fixtures.approve.workflow_id);
  await expect(page.getByRole("button", { name: "Approve package" })).toBeVisible();
  await page.getByRole("button", { name: "Approve package" }).click();
  await expect(page.getByRole("group", { name: "Confirm review decision" })).toContainText(fixtures.approve.workflow_id);
  await expect(page.getByRole("group", { name: "Confirm review decision" })).toContainText(fixtures.approve.migration_id);
  await page.getByRole("button", { name: "Confirm approved" }).click();

  await expect(page.getByRole("status").filter({ hasText: "Decision recorded: approved" })).toBeVisible();
  await expect(page.getByText("synthetic-approver-browser-reviewer", { exact: true })).toBeVisible();
  await page.getByText("Audit events (2)", { exact: true }).click();
  await page.getByText(/review approved ·/).click();
  await expect(page.getByText(/reviewer_identity.*synthetic-approver-browser-reviewer/s)).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve package" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Reject package" })).toHaveCount(0);

  const duplicate = await directDecision(page, fixtures.approve, "approved");
  expect(duplicate.status).toBe(409);
  const conflicting = await directDecision(page, fixtures.approve, "rejected", "Attempted conflict");
  expect(conflicting.status).toBe(409);

  await page.reload();
  await expect(page.locator(".status-pill").filter({ hasText: "approved for target setup" })).toBeVisible();
  await expect(page.getByText("synthetic-approver-browser-reviewer", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve package" })).toHaveCount(0);
  expect(network.some((url) => url.includes("/review-decision"))).toBeTruthy();
  expect(network.some((url) => /\/(apply|execute)(\/|$|\?)/i.test(new URL(url).pathname))).toBeFalsy();
});

test("Approver cannot submit an empty rejection reason and rejection remains terminal after refresh", async ({ page }) => {
  await signInAs(page, "approver");
  await openWorkflow(page, fixtures.reject.workflow_id);
  const requests: string[] = [];
  page.on("request", (request) => requests.push(request.url()));
  await page.getByLabel("Rejection reason").fill("   ");
  await page.getByRole("button", { name: "Reject package" }).click();
  await expect(page.getByRole("alert")).toContainText("non-empty reason");
  expect(requests.some((url) => url.includes("/review-decision"))).toBeFalsy();

  const reason = "The lock and data-loss impact need further review.";
  await page.getByLabel("Rejection reason").fill(reason);
  await page.getByRole("button", { name: "Reject package" }).click();
  await expect(page.getByRole("group", { name: "Confirm review decision" })).toContainText(reason);
  await page.getByRole("button", { name: "Confirm rejected" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Decision recorded: rejected" })).toBeVisible();
  await expect(page.getByText(`Reason: ${reason}`, { exact: true })).toBeVisible();

  await page.reload();
  await expect(page.getByText("rejected", { exact: false }).first()).toBeVisible();
  await expect(page.getByText(`Reason: ${reason}`, { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve package" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Reject package" })).toHaveCount(0);
});

test("Admin-only principal is authorized consistently with backend policy", async ({ page }) => {
  await signInAs(page, "admin");
  await openWorkflow(page, fixtures.admin.workflow_id);
  await expect(page.getByRole("button", { name: "Approve package" })).toBeVisible();
  await page.getByRole("button", { name: "Approve package" }).click();
  await page.getByRole("button", { name: "Confirm approved" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Decision recorded: approved" })).toBeVisible();
  await expect(page.getByText("synthetic-admin-browser-reviewer", { exact: true })).toBeVisible();
});

test("Engineer and unauthenticated direct requests are rejected without decision audit events", async ({ page }) => {
  await signInAs(page, "engineer");
  await openWorkflow(page, fixtures.engineer.workflow_id);
  await expect(page.getByRole("button", { name: "Approve package" })).toHaveCount(0);
  await expect(page.getByText("Your authenticated account does not have the Approver role.", { exact: true })).toBeVisible();
  const engineerResponse = await directDecision(page, fixtures.engineer, "approved");
  expect(engineerResponse.status).toBe(403);
  expect(engineerResponse.body.detail).toMatchObject({ error: "permission_denied" });

  const anonymous = await page.context().browser()!.newContext();
  const anonymousPage = await anonymous.newPage();
  await anonymousPage.goto(`/#workflow/${fixtures.unauthenticated.workflow_id}`);
  await expect(anonymousPage.getByRole("heading", { name: "Sign in to your workspace" })).toBeVisible();
  const anonymousResponse = await anonymous.request.post(
    `${apiOrigin}${apiPrefix}${fixtures.unauthenticated.workflow_id}/review-decision`,
    { data: { decision: "approved", confirm: true, ...fixtures.unauthenticated } },
  );
  expect(anonymousResponse.status()).toBe(401);
  await anonymous.close();

  const audit = await page.evaluate(async (workflowId) => {
    const response = await fetch(`/api/v1/workflows/${workflowId}/audit`);
    return response.json();
  }, fixtures.engineer.workflow_id);
  expect(audit.events.filter((event: { event_type: string }) => event.event_type.startsWith("review_")).length).toBe(0);
});

test("missing, corrupt, mismatched, ineligible, and stale packages fail closed", async ({ page }) => {
  await signInAs(page, "approver");
  for (const [fixture, expected] of [
    ["missing_package", "migration_artifact_not_found"],
    ["corrupt_package", "artifact_integrity_failed"],
    ["report_mismatch", "package_artifact_mismatch"],
    ["ineligible", "Synthetic test fixture is blocked."],
    ["stale", "Marked stale"],
  ] as const) {
    await openWorkflow(page, fixtures[fixture].workflow_id);
    await expect(page.getByRole("button", { name: "Approve package" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Reject package" })).toHaveCount(0);
    await expect(page.getByText(expected, { exact: false }).first()).toBeVisible();
  }
});
