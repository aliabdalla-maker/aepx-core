import { describe, expect, it } from "vitest";
import { ApiError, describeError } from "../lib/api";

describe("Sign-in errors", () => {
  it("distinguishes rejected credentials from an expired session", () => {
    expect(describeError(new ApiError(401, "invalid credentials"))).toContain("Check your email and password");
    expect(describeError(new ApiError(401, "expired"))).toContain("Your session has ended");
    expect(describeError(new ApiError(401, null))).toContain("Your session has ended");
  });
});
