import { NextRequest, NextResponse } from "next/server";
import { fetchLiveRides } from "@/lib/queue-times";
import { cachedJson } from "@/lib/http";
import { rateLimitResponse, type RouteRateLimit } from "@/lib/rate-limit";

/**
 * `export const revalidate` is inert here: fetchLiveRides uses
 * `next: { revalidate: 0 }`, which makes the route dynamic. The Cache-Control
 * header is what caches it.
 */
const CACHE_SECONDS = 300;

/**
 * The CDN keys its cache on the full URL, so `/api/live?anything` misses it
 * and calls queue-times.com. This caps how fast one client can do that; the
 * collector shares that upstream, so getting it rate-limited would stop data
 * collection too.
 */
const RATE_LIMIT: RouteRateLimit = { bucket: "live", limit: 30, windowMs: 60_000 };

export async function GET(req: NextRequest) {
  const limited = rateLimitResponse(req, RATE_LIMIT);
  if (limited) return limited;

  try {
    const rides = await fetchLiveRides();
    return cachedJson({ rides, fetchedAt: new Date().toISOString() }, CACHE_SECONDS);
  } catch (err) {
    const message = err instanceof Error ? err.message : "Failed to fetch live data";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
