import {
  getCrowdScoreForDate,
  getCrowdScoresForMonth,
  ML_FORECAST_DAYS,
  resolveCrowdScore,
  resolveDayForecast,
} from "@/lib/forecast";
import { deriveCrowdScore, HISTORICAL_FALLBACK_CONFIDENCE } from "@/lib/crowd";
import * as queries from "@/lib/forecast-queries";
import { prisma } from "@/lib/db";

/** Crowd-score logic with each query in forecast-queries.ts mocked separately. */
jest.mock("@/lib/forecast-queries", () => ({
  getDailyMlCrowdScores: jest.fn(),
  getHistoricalDowMeanWaits: jest.fn(),
  getRideForecastsForDate: jest.fn(),
  getHistoricalRideWaitsForDate: jest.fn(),
}));

const mockDailyScores = queries.getDailyMlCrowdScores as jest.Mock;
const mockDowMeans = queries.getHistoricalDowMeanWaits as jest.Mock;
const mockMlRides = queries.getRideForecastsForDate as jest.Mock;
const mockHistoricalRides = queries.getHistoricalRideWaitsForDate as jest.Mock;
const mockDateContextFindMany = prisma.dateContext.findMany as jest.Mock;

beforeEach(() => {
  jest.clearAllMocks();
  mockDailyScores.mockResolvedValue(new Map());
  mockDowMeans.mockResolvedValue(new Map());
  mockDateContextFindMany.mockResolvedValue([]);
  mockMlRides.mockResolvedValue([]);
  mockHistoricalRides.mockResolvedValue([]);
});

describe("getCrowdScoresForMonth", () => {
  it("marks all days as unavailable for a month well beyond the 30-day window", async () => {
    // 2030 is always beyond today + ML_FORECAST_DAYS
    const days = await getCrowdScoresForMonth(2030, 1, 16);

    expect(days.length).toBe(31);
    expect(days.every((d) => d.source === "unavailable")).toBe(true);
    expect(days.every((d) => d.crowdScore === null)).toBe(true);
  });

  it("returns every day of a leap-year February", async () => {
    const days = await getCrowdScoresForMonth(2028, 2, 16);
    expect(days.map((d) => d.date).slice(-2)).toEqual(["2028-02-28", "2028-02-29"]);
  });

  it("reads ML scores for the park-local month range and historical means for that month", async () => {
    await getCrowdScoresForMonth(2026, 6, 16);

    // Jun 1 00:00 PDT = 07:00 UTC; Jul 1 00:00 PDT = 07:00 UTC.
    expect(mockDailyScores).toHaveBeenCalledWith(new Date("2026-06-01T07:00:00Z"), new Date("2026-07-01T07:00:00Z"), 16);
    expect(mockDowMeans).toHaveBeenCalledWith(6, 16);
  });

  it("uses historical DOW means for past dates within the forecast window", async () => {
    // June 2, 2025 is a Monday (DOW=1)
    mockDowMeans.mockResolvedValue(new Map([[1, 45]]));

    const days = await getCrowdScoresForMonth(2025, 6, 16);

    const monday = days.find((d) => d.date === "2025-06-02");
    expect(monday!.source).toBe("historical");
    expect(monday!.crowdScore).toBeGreaterThan(0);

    // Non-Monday days with no DOW mean → source: null (within window, no data)
    const tuesday = days.find((d) => d.date === "2025-06-03");
    expect(tuesday!.source).toBeNull();
  });

  it("prefers the ML daily score over the historical fallback", async () => {
    mockDailyScores.mockResolvedValue(new Map([["2025-06-02", 60]]));
    mockDowMeans.mockResolvedValue(new Map([[1, 30]]));

    const days = await getCrowdScoresForMonth(2025, 6, 16);

    const june2 = days.find((d) => d.date === "2025-06-02");
    expect(june2!.source).toBe("ml");
    expect(june2!.crowdScore).toBe(60);
  });

  it("uses the materialized ML score without a post-hoc LLM adjustment", async () => {
    mockDailyScores.mockResolvedValue(new Map([["2025-06-02", 60], ["2025-06-03", 95], ["2025-06-04", 5]]));
    mockDateContextFindMany.mockResolvedValue([
      { date: new Date("2025-06-02T00:00:00Z"), tier: null, specialEvent: null, isHoliday: false },
      { date: new Date("2025-06-03T00:00:00Z"), tier: null, specialEvent: null, isHoliday: false },
      { date: new Date("2025-06-04T00:00:00Z"), tier: null, specialEvent: null, isHoliday: false },
    ]);

    const days = await getCrowdScoresForMonth(2025, 6, 16);
    const score = (date: string) => days.find((d) => d.date === date)!.crowdScore;

    expect(score("2025-06-02")).toBe(60);
    expect(score("2025-06-03")).toBe(95);
    expect(score("2025-06-04")).toBe(5);
  });

  it("applies tier from DateContext to historical crowd score", async () => {
    mockDowMeans.mockResolvedValue(new Map([[1, 60]]));
    mockDateContextFindMany.mockResolvedValue([
      { date: new Date("2025-06-02T00:00:00Z"), tier: 3, specialEvent: null, isHoliday: false },
    ]);

    const days = await getCrowdScoresForMonth(2025, 6, 16);

    const monday = days.find((d) => d.date === "2025-06-02");
    expect(monday!.source).toBe("historical");
    expect(monday!.tier).toBe(3);
    const mondayNoTier = days.find((d) => d.date === "2025-06-09"); // next Monday, no tier
    expect(monday!.crowdScore!).toBeGreaterThan(mondayNoTier!.crowdScore ?? 0);
  });

  it("copies special events and holidays from DateContext, defaulting when absent", async () => {
    mockDateContextFindMany.mockResolvedValue([
      { date: new Date("2025-07-04T00:00:00Z"), tier: 5, specialEvent: "Fireworks", isHoliday: true },
    ]);

    const days = await getCrowdScoresForMonth(2025, 7, 16);
    const july4 = days.find((d) => d.date === "2025-07-04")!;
    const july5 = days.find((d) => d.date === "2025-07-05")!;

    expect([july4.tier, july4.specialEvent, july4.isHoliday]).toEqual([5, "Fireworks", true]);
    expect([july5.tier, july5.specialEvent, july5.isHoliday]).toEqual([null, null, false]);
  });

  it("ML_FORECAST_DAYS is 30", () => {
    // Sync check: if this changes, verify the calendar UI still makes sense
    expect(ML_FORECAST_DAYS).toBe(30);
  });
});

describe("getCrowdScoreForDate", () => {
  it("returns the daily score for that park date", async () => {
    mockDailyScores.mockResolvedValue(new Map([["2026-06-01", 42]]));

    expect(await getCrowdScoreForDate("2026-06-01", 16)).toBe(42);
    expect(mockDailyScores).toHaveBeenCalledWith(new Date("2026-06-01T07:00:00Z"), new Date("2026-06-02T07:00:00Z"), 16);
  });

  it("returns null when no forecast covers the date", async () => {
    expect(await getCrowdScoreForDate("2026-06-01", 16)).toBeNull();
  });

  it("keys a Date argument by its Pacific date, not its UTC date", async () => {
    // 03:00 UTC on Jun 2 is still 20:00 on Jun 1 in Anaheim.
    mockDailyScores.mockResolvedValue(new Map([["2026-06-01", 33], ["2026-06-02", 99]]));

    expect(await getCrowdScoreForDate(new Date("2026-06-02T03:00:00Z"), 16)).toBe(33);
  });
});

describe("resolveCrowdScore", () => {
  it.each([
    [{ mlScore: 10, historicalScore: 20, isBeyondWindow: true }, { crowdScore: 10, source: "ml" }],
    [{ mlScore: null, historicalScore: 20, isBeyondWindow: false }, { crowdScore: 20, source: "historical" }],
    [{ mlScore: null, historicalScore: 20, isBeyondWindow: true }, { crowdScore: null, source: "unavailable" }],
    [{ mlScore: null, historicalScore: null, isBeyondWindow: true }, { crowdScore: null, source: "unavailable" }],
    [{ mlScore: null, historicalScore: null, isBeyondWindow: false }, { crowdScore: null, source: null }],
    [{ mlScore: 0, historicalScore: 20, isBeyondWindow: false }, { crowdScore: 0, source: "ml" }],
    [{ mlScore: null, historicalScore: 0, isBeyondWindow: false }, { crowdScore: 0, source: "historical" }],
  ])("%j → %j", (input, expected) => {
    expect(resolveCrowdScore(input)).toEqual(expected);
  });
});

describe("resolveDayForecast", () => {
  const mlRide = {
    rideId: 1, rideName: "Space Mountain", landName: "Tomorrowland",
    avgWait: 45, peakWait: 70, mlConfidence: 0.85,
  };
  const historicalRide = (rideId: number, avgWait: number) => ({
    rideId, rideName: `Ride ${rideId}`, landName: "Land", avgWait, peakWait: avgWait + 20,
  });

  it("returns the ML projection with the park's ML crowd score", async () => {
    mockMlRides.mockResolvedValue([mlRide]);
    mockDailyScores.mockResolvedValue(new Map([["2026-06-01", 64]]));

    expect(await resolveDayForecast("2026-06-01", 16)).toEqual({
      forecasts: [mlRide], crowdScore: 64, source: "ml",
    });
    expect(mockHistoricalRides).not.toHaveBeenCalled();
  });

  it("keeps a null ML crowd score instead of substituting a historical one", async () => {
    mockMlRides.mockResolvedValue([mlRide]);

    expect(await resolveDayForecast("2026-06-01", 16)).toEqual({
      forecasts: [mlRide], crowdScore: null, source: "ml",
    });
    expect(mockHistoricalRides).not.toHaveBeenCalled();
  });

  it("ignores an orphan ML crowd score when no ride projection exists", async () => {
    mockDailyScores.mockResolvedValue(new Map([["2026-06-01", 64]]));

    expect(await resolveDayForecast("2026-06-01", 16)).toEqual({
      forecasts: [], crowdScore: null, source: "unavailable",
    });
  });

  it("falls back to historical rides scored from their mean average wait", async () => {
    mockHistoricalRides.mockResolvedValue([historicalRide(1, 20), historicalRide(2, 60)]);

    const day = await resolveDayForecast("2026-06-01", 16);

    expect(day.source).toBe("historical");
    expect(day.crowdScore).toBe(deriveCrowdScore(40));
    expect(day.forecasts).toEqual([
      { ...historicalRide(1, 20), mlConfidence: HISTORICAL_FALLBACK_CONFIDENCE },
      { ...historicalRide(2, 60), mlConfidence: HISTORICAL_FALLBACK_CONFIDENCE },
    ]);
  });

  it("scores a single all-zero historical ride as 0, not NaN", async () => {
    mockHistoricalRides.mockResolvedValue([historicalRide(1, 0)]);

    expect((await resolveDayForecast("2026-06-01", 16)).crowdScore).toBe(0);
  });

  it("reports unavailable when neither source has rides", async () => {
    expect(await resolveDayForecast("2026-06-01", 16)).toEqual({
      forecasts: [], crowdScore: null, source: "unavailable",
    });
  });

  it.each([16, 17] as const)("passes park %i to every query", async (parkId) => {
    await resolveDayForecast("2026-06-01", parkId);

    expect(mockMlRides).toHaveBeenCalledWith("2026-06-01", parkId);
    expect(mockDailyScores).toHaveBeenCalledWith(expect.any(Date), expect.any(Date), parkId);
    expect(mockHistoricalRides).toHaveBeenCalledWith("2026-06-01", parkId);
  });

  it("propagates a query failure instead of reporting the day as unavailable", async () => {
    mockMlRides.mockRejectedValue(new Error("db down"));

    await expect(resolveDayForecast("2026-06-01", 16)).rejects.toThrow("db down");
  });

  it("propagates a historical query failure", async () => {
    mockHistoricalRides.mockRejectedValue(new Error("archive down"));

    await expect(resolveDayForecast("2026-06-01", 16)).rejects.toThrow("archive down");
  });
});
