import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { prisma } from "@/lib/db";
import { cachedJson } from "@/lib/http";
import { rateLimitResponse, type RouteRateLimit } from "@/lib/rate-limit";
import { DISNEYLAND_PARK_ID, isParkId, type ParkId } from "@/lib/parks";

/** Predicted-vs-actual points for one ride, for the accuracy chart. */
export const dynamic = "force-dynamic";

const CACHE_SECONDS = 1800;
const WINDOW_DAYS = 30;
const DEFAULT_LIMIT = 48;
const MAX_LIMIT = 500;

/** rideId × limit × park are caller-chosen cache keys; cap the misses one client can force. */
const RATE_LIMIT: RouteRateLimit = { bucket: "accuracy-ride", limit: 30, windowMs: 60_000 };

const ParamsSchema = z.object({
  rideId: z.coerce.number().int().positive(),
});

const QuerySchema = z.object({
  limit: z.coerce.number().int().min(1).max(MAX_LIMIT).default(DEFAULT_LIMIT),
  park: z.coerce.number().int().refine(isParkId, { message: "Invalid park" }),
});

type Row = {
  predictedFor: Date;
  predictedWait: number;
  actualWait: number;
  absError: number;
};

export async function GET(
  req: NextRequest,
  { params }: { params: Promise<{ rideId: string }> }
) {
  const limited = rateLimitResponse(req, RATE_LIMIT);
  if (limited) return limited;

  const parsedParams = ParamsSchema.safeParse(await params);
  if (!parsedParams.success) {
    return NextResponse.json({ error: "Invalid ride id" }, { status: 400 });
  }

  const parsedQuery = QuerySchema.safeParse({
    limit: req.nextUrl.searchParams.get("limit") ?? undefined,
    park: req.nextUrl.searchParams.get("park") ?? String(DISNEYLAND_PARK_ID),
  });
  if (!parsedQuery.success) {
    return NextResponse.json(
      { error: parsedQuery.error.flatten().fieldErrors },
      { status: 400 }
    );
  }

  const { rideId } = parsedParams.data;
  const { limit } = parsedQuery.data;
  const parkId = parsedQuery.data.park as ParkId;

  // Newest first so LIMIT keeps the most recent points, then reversed below so
  // the chart receives them in chronological order.
  const rows = await prisma.$queryRaw<Row[]>`
    SELECT
      df."forecastFor"  AS "predictedFor",
      df."predictedWait",
      w."waitTime"      AS "actualWait",
      ABS(df."predictedWait" - w."waitTime") AS "absError"
    FROM "DailyForecast" df
    JOIN "WaitTimeRecord" w
      ON  w."rideId"     = df."rideId"
      AND w."parkId"     = df."parkId"
      AND w."windowedAt" = df."forecastFor"
      AND w."isOpen"     = true
    JOIN "RideCatalog" catalog
      ON  catalog."parkId" = df."parkId"
      AND catalog."rideId" = df."rideId"
      AND catalog."isActive" = true
    WHERE df."parkId" = ${parkId}
      AND df."rideId" = ${rideId}
      AND df."forecastFor" >= NOW() - (${WINDOW_DAYS} * INTERVAL '1 day')
      AND df."forecastFor" < NOW()
    ORDER BY df."forecastFor" DESC
    LIMIT ${limit}
  `;

  return cachedJson(
    {
      rideId,
      parkId,
      rows: rows
        .map((r) => ({
          predictedFor:
            r.predictedFor instanceof Date
              ? r.predictedFor.toISOString()
              : String(r.predictedFor),
          predictedWait: Number(r.predictedWait),
          actualWait: Number(r.actualWait),
          absError: Number(r.absError),
        }))
        .reverse(),
    },
    CACHE_SECONDS
  );
}
