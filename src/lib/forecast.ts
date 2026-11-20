import { prisma } from "./db";
import { deriveCrowdScore, HISTORICAL_FALLBACK_CONFIDENCE } from "./crowd";
import {
  getDailyMlCrowdScores,
  getHistoricalDowMeanWaits,
  getHistoricalRideWaitsForDate,
  getRideForecastsForDate,
  type RideDayForecast,
} from "./forecast-queries";
import {
  dateContextMonthRangeUtc,
  addParkDays,
  normalizeParkDateKey,
  parkDateKey,
  parkDateDow,
  parkDateRangeUtc,
  parkMonthRangeUtc,
} from "./park-time";
import type { ParkId } from "./parks";

/**
 * Crowd-score logic. The SQL it depends on lives in ./forecast-queries, so
 * unit tests can mock each query separately.
 */

export const ML_FORECAST_DAYS = 30;

/** Mean ML crowd score for one park date, or null when no forecast covers it. */
export async function getCrowdScoreForDate(
  date: Date | string,
  parkId: ParkId
): Promise<number | null> {
  const { start, endExclusive } = parkDateRangeUtc(date);
  const scores = await getDailyMlCrowdScores(start, endExclusive, parkId);
  return scores.get(normalizeParkDateKey(date)) ?? null;
}

export type DayForecastSource = "ml" | "historical" | "unavailable";

/** One park date's per-ride forecasts and crowd score, from whichever source has data. */
export type DayForecast = {
  forecasts: RideDayForecast[];
  crowdScore: number | null;
  source: DayForecastSource;
};

/**
 * The single fallback policy for one park date, shared by the forecast,
 * narration and chat routes:
 *
 * 1. ML: the nightly RideDayForecast projection, scored by ParkDayForecast.
 * 2. Historical: same-weekday averages from HourlyWaitSummary, scored from the
 *    mean of the rides' average waits, at HISTORICAL_FALLBACK_CONFIDENCE.
 * 3. Unavailable: no rides and no score.
 *
 * The ML crowd score is returned as-is even when null: a projection without a
 * park score is a pipeline fault to surface, not something to paper over with
 * a historical score that disagrees with the rides beside it.
 */
export async function resolveDayForecast(date: Date | string, parkId: ParkId): Promise<DayForecast> {
  const [mlRides, mlCrowdScore] = await Promise.all([
    getRideForecastsForDate(date, parkId),
    getCrowdScoreForDate(date, parkId),
  ]);
  if (mlRides.length > 0) {
    return { forecasts: mlRides, crowdScore: mlCrowdScore, source: "ml" };
  }

  const historical = await getHistoricalRideWaitsForDate(date, parkId);
  if (historical.length === 0) {
    return { forecasts: [], crowdScore: null, source: "unavailable" };
  }

  const forecasts = historical.map((ride): RideDayForecast => ({
    ...ride,
    mlConfidence: HISTORICAL_FALLBACK_CONFIDENCE,
  }));
  const meanAvgWait = forecasts.reduce((sum, ride) => sum + ride.avgWait, 0) / forecasts.length;
  return { forecasts, crowdScore: deriveCrowdScore(meanAvgWait), source: "historical" };
}

export type DayCrowdScore = {
  date: string;
  crowdScore: number | null;
  source: "ml" | "historical" | "unavailable" | null;
  tier: number | null;
  specialEvent: string | null;
  isHoliday: boolean;
};

export function resolveCrowdScore({
  mlScore,
  historicalScore,
  isBeyondWindow,
}: {
  mlScore: number | null;
  historicalScore: number | null;
  isBeyondWindow: boolean;
}): { crowdScore: number | null; source: DayCrowdScore["source"] } {
  if (mlScore !== null) return { crowdScore: mlScore, source: "ml" };
  if (!isBeyondWindow && historicalScore !== null) return { crowdScore: historicalScore, source: "historical" };
  if (isBeyondWindow) return { crowdScore: null, source: "unavailable" };
  return { crowdScore: null, source: null };
}

export async function getCrowdScoresForMonth(
  year: number,
  month: number,
  parkId: ParkId
): Promise<DayCrowdScore[]> {
  const { start, endExclusive } = parkMonthRangeUtc(year, month);
  const dateContextRange = dateContextMonthRangeUtc(year, month);

  const [mlScoreByDate, meanWaitByDow, dateContexts] = await Promise.all([
    getDailyMlCrowdScores(start, endExclusive, parkId),
    // Kept as a raw mean wait so each date's own tier can scale it below.
    getHistoricalDowMeanWaits(month, parkId),
    prisma.dateContext.findMany({
      where: {
        parkId,
        date: { gte: dateContextRange.start, lt: dateContextRange.endExclusive },
      },
      select: { date: true, tier: true, specialEvent: true, isHoliday: true },
    }),
  ]);

  // DateContext.date is midnight UTC standing for the park date, so its UTC
  // calendar date is the key.
  const contextByDate = new Map(dateContexts.map((c) => [c.date.toISOString().slice(0, 10), c]));

  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const windowCutoffKey = addParkDays(parkDateKey(new Date()), ML_FORECAST_DAYS);

  const results: DayCrowdScore[] = [];
  for (let d = 1; d <= daysInMonth; d++) {
    const key = `${year}-${String(month).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
    const context = contextByDate.get(key);
    const tier = context?.tier ?? null;

    const mlScore = mlScoreByDate.get(key) ?? null;
    const dowMeanWait = meanWaitByDow.get(parkDateDow(key)) ?? null;
    const historicalScore = dowMeanWait !== null ? deriveCrowdScore(dowMeanWait, tier ?? undefined) : null;

    const { crowdScore, source } = resolveCrowdScore({
      mlScore,
      historicalScore,
      isBeyondWindow: key > windowCutoffKey,
    });

    results.push({
      date: key,
      crowdScore,
      source,
      tier,
      specialEvent: context?.specialEvent ?? null,
      isHoliday: context?.isHoliday ?? false,
    });
  }
  return results;
}
