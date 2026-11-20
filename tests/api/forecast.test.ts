import { NextRequest } from "next/server";
import { GET } from "@/app/api/forecast/route";
import { _resetRateLimits } from "@/lib/rate-limit";
import * as forecastLib from "@/lib/forecast";
import * as queries from "@/lib/forecast-queries";

/**
 * Route behaviour only. The ML → historical → unavailable policy itself is
 * covered by resolveDayForecast's tests in tests/lib/forecast.test.ts.
 */

jest.mock("@/lib/forecast-queries", () => ({ getRecentCollectRuns: jest.fn() }));
jest.mock("@/lib/forecast", () => ({ resolveDayForecast: jest.fn() }));

const mockGetRuns = queries.getRecentCollectRuns as jest.Mock;
const mockResolveDay = forecastLib.resolveDayForecast as jest.Mock;

function makeReq(query: string) {
  return new NextRequest(new URL(`http://localhost/api/forecast?${query}`));
}

const spaceMountain = {
  rideId: 1, rideName: "Space Mountain", landName: "Tomorrowland",
  avgWait: 45, peakWait: 70, mlConfidence: 0.85,
};
const historicalSpaceMountain = { ...spaceMountain, avgWait: 60, peakWait: 90, mlConfidence: 0.25 };
const recentRun = { success: true, ranAt: new Date() };

beforeEach(() => {
  jest.clearAllMocks();
  _resetRateLimits();
  recentRun.ranAt = new Date();
  mockResolveDay.mockResolvedValue({ forecasts: [spaceMountain], crowdScore: 60, source: "ml" });
  mockGetRuns.mockResolvedValue([recentRun]);
});

describe("forecast route — response body", () => {
  it("returns the resolved ML day without waiting for narration", async () => {
    const body = await (await GET(makeReq("date=2026-06-01&park=16"))).json();

    expect(body).toEqual({
      date: "2026-06-01", parkId: 16, source: "ml", crowdScore: 60,
      crowdNarration: null, forecasts: [spaceMountain], dataQualityOk: true,
      lastCollectedAt: recentRun.ranAt.toISOString(),
    });
  });

  it("returns a historical day with its source", async () => {
    mockResolveDay.mockResolvedValue({ forecasts: [historicalSpaceMountain], crowdScore: 90, source: "historical" });

    const body = await (await GET(makeReq("date=2026-06-01&park=17"))).json();
    expect(body).toMatchObject({ source: "historical", crowdScore: 90, forecasts: [historicalSpaceMountain] });
  });

  it("returns unavailable instead of calling an LLM when there is no data", async () => {
    mockResolveDay.mockResolvedValue({ forecasts: [], crowdScore: null, source: "unavailable" });

    const body = await (await GET(makeReq("date=2026-06-01&park=16"))).json();
    expect(body).toMatchObject({ source: "unavailable", crowdScore: null, crowdNarration: null, forecasts: [] });
  });
});

describe("forecast route — park scoping", () => {
  it.each([16, 17])("resolves the day for park %i", async (park) => {
    await GET(makeReq(`date=2026-06-01&park=${park}`));
    expect(mockResolveDay).toHaveBeenCalledWith("2026-06-01", park);
  });

  it("defaults a missing park to Disneyland", async () => {
    const body = await (await GET(makeReq("date=2026-06-01"))).json();
    expect(mockResolveDay).toHaveBeenCalledWith("2026-06-01", 16);
    expect(body.parkId).toBe(16);
  });
});

describe("forecast route — data quality", () => {
  it("reads the last three collect runs", async () => {
    await GET(makeReq("date=2026-06-01&park=16"));
    expect(mockGetRuns).toHaveBeenCalledWith(3);
  });

  it("marks collection data stale after three missed collector windows", async () => {
    mockGetRuns.mockResolvedValue([{ success: true, ranAt: new Date(Date.now() - 91 * 60_000) }]);
    expect((await (await GET(makeReq("date=2026-06-01&park=16"))).json()).dataQualityOk).toBe(false);
  });

  it("uses the newest successful run, skipping failed ones", async () => {
    const good = new Date(Date.now() - 10 * 60_000);
    mockGetRuns.mockResolvedValue([{ success: false, ranAt: new Date() }, { success: true, ranAt: good }]);

    const body = await (await GET(makeReq("date=2026-06-01&park=16"))).json();
    expect(body).toMatchObject({ dataQualityOk: true, lastCollectedAt: good.toISOString() });
  });

  it("is not ok when there is no successful run at all", async () => {
    mockGetRuns.mockResolvedValue([{ success: false, ranAt: new Date() }]);

    const body = await (await GET(makeReq("date=2026-06-01&park=16"))).json();
    expect(body).toMatchObject({ dataQualityOk: false, lastCollectedAt: null });
  });
});

describe("forecast route — validation and caching", () => {
  it.each(["not-a-date", "2026/06/01", "2026-13-01", "2026-02-31", ""])("rejects invalid date %s", async (date) => {
    expect((await GET(makeReq(`date=${date}&park=16`))).status).toBe(400);
    expect(mockResolveDay).not.toHaveBeenCalled();
  });

  it.each(["999", "abc", "16.5"])("rejects park %s before querying", async (park) => {
    expect((await GET(makeReq(`date=2026-06-01&park=${park}`))).status).toBe(400);
    expect(mockResolveDay).not.toHaveBeenCalled();
  });

  it("sets a CDN cache header", async () => {
    const response = await GET(makeReq("date=2026-06-01&park=16"));
    expect(response.headers.get("Cache-Control")).toContain("s-maxage=1800");
  });
});
