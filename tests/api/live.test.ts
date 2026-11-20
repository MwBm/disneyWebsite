import { NextRequest } from "next/server";
import { GET } from "@/app/api/live/route";
import { _resetRateLimits } from "@/lib/rate-limit";
import * as queueTimes from "@/lib/queue-times";

jest.mock("@/lib/queue-times", () => ({ fetchLiveRides: jest.fn() }));

const mockFetchLive = queueTimes.fetchLiveRides as jest.Mock;

function req(query = "", ip = "1.1.1.1") {
  return new NextRequest(`http://localhost/api/live${query}`, { headers: { "x-forwarded-for": ip } });
}

const ride = {
  id: 1, name: "Space Mountain", landName: "Tomorrowland",
  isOpen: true, waitTime: 40, lastUpdated: new Date("2026-06-01T17:00:00Z"),
};

beforeEach(() => {
  jest.clearAllMocks();
  _resetRateLimits();
  mockFetchLive.mockResolvedValue([ride]);
});

describe("live route", () => {
  it("returns live rides with a fetch timestamp and a 5-minute CDN cache", async () => {
    const res = await GET(req());
    const body = await res.json();

    expect(res.status).toBe(200);
    expect(body.rides).toEqual([{ ...ride, lastUpdated: ride.lastUpdated.toISOString() }]);
    expect(Number.isNaN(Date.parse(body.fetchedAt))).toBe(false);
    expect(res.headers.get("Cache-Control")).toContain("s-maxage=300");
  });

  it("returns 502 with the upstream message when queue-times.com fails", async () => {
    mockFetchLive.mockRejectedValue(new Error("queue-times.com returned 503 for park 16"));

    const res = await GET(req());
    expect(res.status).toBe(502);
    expect(await res.json()).toEqual({ error: "queue-times.com returned 503 for park 16" });
  });

  it("returns a generic 502 message for a non-Error rejection", async () => {
    mockFetchLive.mockRejectedValue("boom");

    expect(await (await GET(req())).json()).toEqual({ error: "Failed to fetch live data" });
  });

  it("rate-limits cache-busting query strings without calling upstream", async () => {
    for (let i = 0; i < 30; i++) expect((await GET(req(`?bust=${i}`))).status).toBe(200);
    mockFetchLive.mockClear();

    const res = await GET(req("?bust=final"));
    expect(res.status).toBe(429);
    expect(res.headers.get("Retry-After")).not.toBeNull();
    expect(mockFetchLive).not.toHaveBeenCalled();
  });

  it("limits each client independently", async () => {
    for (let i = 0; i < 30; i++) await GET(req("", "1.1.1.1"));

    expect((await GET(req("", "1.1.1.1"))).status).toBe(429);
    expect((await GET(req("", "2.2.2.2"))).status).toBe(200);
  });
});
