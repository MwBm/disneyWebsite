import { NextRequest } from "next/server";
import { GET } from "@/app/api/accuracy/rides/[rideId]/route";
import { prisma } from "@/lib/db";
import { _resetRateLimits } from "@/lib/rate-limit";

const mockQueryRaw = prisma.$queryRaw as jest.Mock;

function call(rideId: string, query = "park=16", ip = "1.1.1.1") {
  const req = new NextRequest(`http://localhost/api/accuracy/rides/${rideId}?${query}`, {
    headers: { "x-forwarded-for": ip },
  });
  return GET(req, { params: Promise.resolve({ rideId }) });
}

/** The route's tagged-template values, in order: parkId, rideId, window days, limit. */
function lastValues(): unknown[] {
  const [, ...values] = mockQueryRaw.mock.calls.at(-1)!;
  return values;
}

beforeEach(() => {
  jest.clearAllMocks();
  _resetRateLimits();
  mockQueryRaw.mockResolvedValue([]);
});

describe("accuracy ride route — results", () => {
  it("returns newest-first rows in chronological order with numeric fields", async () => {
    mockQueryRaw.mockResolvedValue([
      { predictedFor: new Date("2026-06-01T18:00:00Z"), predictedWait: BigInt(40), actualWait: "35", absError: 5 },
      { predictedFor: new Date("2026-06-01T17:30:00Z"), predictedWait: 30, actualWait: 45, absError: BigInt(15) },
    ]);

    const res = await call("7", "park=17");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({
      rideId: 7,
      parkId: 17,
      rows: [
        { predictedFor: "2026-06-01T17:30:00.000Z", predictedWait: 30, actualWait: 45, absError: 15 },
        { predictedFor: "2026-06-01T18:00:00.000Z", predictedWait: 40, actualWait: 35, absError: 5 },
      ],
    });
    expect(res.headers.get("Cache-Control")).toContain("s-maxage=1800");
  });

  it("passes through a non-Date timestamp as a string", async () => {
    mockQueryRaw.mockResolvedValue([
      { predictedFor: "2026-06-01 18:00:00", predictedWait: 1, actualWait: 1, absError: 0 },
    ]);

    expect((await (await call("7")).json()).rows[0].predictedFor).toBe("2026-06-01 18:00:00");
  });

  it("returns an empty list for a ride with no matched points", async () => {
    expect((await (await call("7")).json()).rows).toEqual([]);
  });

  it("scopes the query to park and ride with the default limit of 48", async () => {
    await call("7", "park=17");
    expect(lastValues()).toEqual([17, 7, 30, 48]);
  });

  it("defaults a missing park to Disneyland", async () => {
    await call("7", "");
    expect(lastValues()[0]).toBe(16);
  });

  it.each(["1", "500"])("accepts limit=%s", async (limit) => {
    await call("7", `park=16&limit=${limit}`);
    expect(lastValues()[3]).toBe(Number(limit));
  });
});

describe("accuracy ride route — validation", () => {
  it.each(["0", "-1", "abc", "1.5"])("rejects ride id %s before querying", async (rideId) => {
    expect((await call(rideId)).status).toBe(400);
    expect(mockQueryRaw).not.toHaveBeenCalled();
  });

  it.each(["park=99", "park=16&limit=0", "park=16&limit=501", "park=16&limit=abc"])(
    "rejects %s before querying",
    async (query) => {
      expect((await call("7", query)).status).toBe(400);
      expect(mockQueryRaw).not.toHaveBeenCalled();
    }
  );
});

describe("accuracy ride route — rate limit", () => {
  it("returns 429 without querying once a client enumerates past 30 requests a minute", async () => {
    for (let i = 1; i <= 30; i++) expect((await call(String(i))).status).toBe(200);
    mockQueryRaw.mockClear();

    expect((await call("31")).status).toBe(429);
    expect(mockQueryRaw).not.toHaveBeenCalled();
  });

  it("rate-limits before validating, so invalid input still counts", async () => {
    for (let i = 0; i < 30; i++) await call("abc");
    expect((await call("7")).status).toBe(429);
  });
});
