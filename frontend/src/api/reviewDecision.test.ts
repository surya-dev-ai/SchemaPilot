import { afterEach, describe, expect, it, vi } from "vitest";
import * as client from "./client";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

type DecisionPayload = {
  decision: "approved" | "rejected";
  confirm: boolean;
  artifact_checksum: string;
  report_checksum: string;
  evidence_fingerprint: string;
  reason?: string;
};

type SubmitDecision = (workflowId: string, payload: DecisionPayload) => Promise<unknown>;

function reviewDecisionOperation(): SubmitDecision {
  const candidate = (client as unknown as Record<string, unknown>).submitReviewDecision;
  expect(candidate, "Phase 7 review-decision API operation is not implemented").toBeTypeOf(
    "function",
  );
  return candidate as SubmitDecision;
}

function stubJson(payload: unknown, status = 200): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
    new Response(JSON.stringify(payload), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const packageEvidence = {
  artifact_checksum: "sha256:artifact",
  report_checksum: "sha256:report",
  evidence_fingerprint: "sha256:evidence",
};

describe("Phase 7 target-independent review decision API contract", () => {
  it("approves the exact package without sending reviewer identity or target details", async () => {
    const fetchMock = stubJson({ decision: "approved", workflow_state: "approved_for_target_setup" });
    await reviewDecisionOperation()("workflow-1", {
      decision: "approved",
      confirm: true,
      ...packageEvidence,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/workflows/workflow-1/review-decision",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          decision: "approved",
          confirm: true,
          ...packageEvidence,
        }),
      }),
    );
    const requestBody = JSON.parse(fetchMock.mock.calls[0][1].body as string) as Record<
      string,
      unknown
    >;
    expect(requestBody).not.toHaveProperty("reviewer_identity");
    expect(requestBody).not.toHaveProperty("target_identity");
    expect(requestBody).not.toHaveProperty("target_database_url");
    expect(requestBody).not.toHaveProperty("execute");
  });

  it("rejects the exact package with the reviewer reason", async () => {
    const fetchMock = stubJson({ decision: "rejected", workflow_state: "rejected" });
    await reviewDecisionOperation()("workflow-1", {
      decision: "rejected",
      confirm: true,
      ...packageEvidence,
      reason: "The proposed lock strategy is unsafe.",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/workflows/workflow-1/review-decision",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          decision: "rejected",
          confirm: true,
          ...packageEvidence,
          reason: "The proposed lock strategy is unsafe.",
        }),
      }),
    );
  });

  it("does not submit an empty rejection reason", async () => {
    const fetchMock = stubJson({ decision: "rejected" });
    const submit = reviewDecisionOperation();
    await expect(
      Promise.resolve().then(() =>
        submit("workflow-1", {
          decision: "rejected",
          confirm: true,
          ...packageEvidence,
          reason: "   ",
        }),
      ),
    ).rejects.toThrow(/reason/i);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("surfaces a safe API conflict without translating it into success", async () => {
    stubJson(
      { detail: { error: "stale_review_evidence", message: "Refresh the review package." } },
      409,
    );
    await expect(
      reviewDecisionOperation()("workflow-1", {
        decision: "approved",
        confirm: true,
        ...packageEvidence,
      }),
    ).rejects.toMatchObject({ status: 409, code: "stale_review_evidence" });
  });
});
