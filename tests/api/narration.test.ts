import { NextRequest } from "next/server";
import { GET } from "@/app/api/forecast/narration/route";
import { _resetRateLimits } from "@/lib/rate-limit";
import * as forecastLib from "@/lib/forecast";
import * as groq from "@/lib/groq";

jest.mock("@/lib/forecast", () => ({ resolveDayForecast: jest.fn() }));
jest.mock("@/lib/groq", () => ({ narrateForecast: jest.fn() }));

const mockResolveDay = forecastLib.resolveDayForecast as jest.Mock;
const mockNarrate = groq.narrateForecast as jest.Mock;

const ride = {
  rideId: 1, rideName: "Space Mountain", landName: "Tomorrowland",
  avgWait: 45, peakWait: 70, mlConfidence: 0.85,
};

function makeReq(query: string) {
  return new NextRequest(new URL(`http://localhost/api/forecast/narration?${query}`));
}

beforeEach(() => {
  jest.clearAllMocks();
  _resetRateLimits();
  mockResolveDay.mockResolvedValue({ forecasts: [ride], crowdScore: 60, source: "ml" });
  mockNarrate.mockResolvedValue("Arrive early.");
});

describe("forecast narration route", () => {
  it("narrates the resolved day for the requested park", async () => {
    const body = await (await GET(makeReq("date=2026-06-01&park=17"))).json();

    expect(body).toEqual({ date: "2026-06-01", parkId: 17, narration: "Arrive early." });
    expect(mockResolveDay).toHaveBeenCalledWith("2026-06-01", 17);
    expect(mockNarrate).toHaveBeenCalledWith(60, [ride], expect.any(Date));
  });

  it("narrates a historical day too", async () => {
    mockResolveDay.mockResolvedValue({ forecasts: [ride], crowdScore: 40, source: "historical" });

    await GET(makeReq("date=2026-06-01&park=16"));
    expect(mockNarrate).toHaveBeenCalledWith(40, [ride], expect.any(Date));
  });

  it("defaults a missing park to Disneyland", async () => {
    await GET(makeReq("date=2026-06-01"));
    expect(mockResolveDay).toHaveBeenCalledWith("2026-06-01", 16);
  });

  it.each([
    ["no data", { forecasts: [], crowdScore: null, source: "unavailable" }],
    ["rides without a crowd score", { forecasts: [ride], crowdScore: null, source: "ml" }],
  ])("returns null narration without calling the LLM for %s", async (_label, day) => {
    mockResolveDay.mockResolvedValue(day);

    const body = await (await GET(makeReq("date=2026-06-01&park=16"))).json();
    expect(body.narration).toBeNull();
    expect(mockNarrate).not.toHaveBeenCalled();
  });

  it("narrates a crowd score of 0 rather than treating it as missing", async () => {
    mockResolveDay.mockResolvedValue({ forecasts: [ride], crowdScore: 0, source: "ml" });

    await GET(makeReq("date=2026-06-01&park=16"));
    expect(mockNarrate).toHaveBeenCalledWith(0, [ride], expect.any(Date));
  });

  it("returns null narration when the LLM call fails", async () => {
    mockNarrate.mockRejectedValue(new Error("groq down"));
    jest.spyOn(console, "error").mockImplementation(() => {});

    const response = await GET(makeReq("date=2026-06-01&park=16"));
    expect(response.status).toBe(200);
    expect((await response.json()).narration).toBeNull();
  });

  it.each(["date=2026-02-31&park=16", "date=2026-06-01&park=99", "park=16"])(
    "rejects %s before querying",
    async (query) => {
      expect((await GET(makeReq(query))).status).toBe(400);
      expect(mockResolveDay).not.toHaveBeenCalled();
    }
  );
});
