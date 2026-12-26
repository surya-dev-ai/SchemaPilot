import { afterEach, describe, expect, it, vi } from "vitest";
import * as client from "./client";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function packageOperation(): (workflowId: string) => Promise<unknown> {
  const candidate = (client as unknown as Record<string, unknown>).getWorkflowPackage;
  expect(candidate, "Saved workflow package API operation is not implemented").toBeTypeOf("function");
  return candidate as (workflowId: string) => Promise<unknown>;
}

describe("saved workflow migration package API", () => {
  it("retrieves the exact saved package for the workflow", async () => {
    const saved = {
      workflow_id: "workflow/one",
      migration_id: "sp123456789012",
      artifact_id: "sp123456789012",
      artifact_checksum: "sha256:artifact",
      report_checksum: "sha256:report",
      upgrade_sql: "ALTER TABLE users ADD COLUMN x text;\n",
      downgrade_sql: "ALTER TABLE users DROP COLUMN x;\n",
      alembic_source: "revision = 'sp123456789012'\n",
      artifact_verified: true,
    };
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(saved), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await packageOperation()("workflow/one");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/workflows/workflow%2Fone/package",
      expect.objectContaining({ headers: expect.objectContaining({ Accept: "application/json" }) }),
    );
    expect(result).toEqual(saved);
  });

  it("surfaces package integrity errors safely", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
      detail: { error: "artifact_integrity_failed", message: "Saved package verification failed." },
    }), { status: 409, headers: { "Content-Type": "application/json" } })));
    await expect(packageOperation()("workflow-1")).rejects.toMatchObject({
      status: 409,
      code: "artifact_integrity_failed",
    });
  });
});
