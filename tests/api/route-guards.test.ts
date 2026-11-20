import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";

/**
 * Every API route must be either Bearer-guarded (cron/admin) or rate-limited
 * with its own bucket. The CDN keys its cache on the full URL, so any query
 * string reaches the handler; a route with neither guard is an unmetered path
 * to the database or an upstream API.
 *
 * This is a source scan rather than a behavioural test so that a new route
 * fails here the moment it is added, before anyone writes tests for it.
 */

const API_DIR = path.join(__dirname, "../../src/app/api");

function routeFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return routeFiles(full);
    return entry.name === "route.ts" ? [full] : [];
  });
}

const routes = routeFiles(API_DIR).map((file) => ({
  name: path.relative(API_DIR, path.dirname(file)),
  source: readFileSync(file, "utf8"),
}));

const BEARER = /requireBearer\(req\)/;
const RATE_LIMITED = /rateLimitResponse\(req, RATE_LIMIT\)/;
const BUCKET = /const RATE_LIMIT: RouteRateLimit = \{ bucket: "([^"]+)"/;
const HANDLER = /export async function (GET|POST|PUT|PATCH|DELETE)\b/g;

describe("API route guards", () => {
  it("finds the routes (guards against a silently empty scan)", () => {
    expect(routes.length).toBeGreaterThanOrEqual(11);
  });

  it.each(routes.map((r) => [r.name, r.source]))("%s is Bearer-guarded or rate-limited", (_name, source) => {
    expect(BEARER.test(source) || RATE_LIMITED.test(source)).toBe(true);
  });

  it.each(routes.map((r) => [r.name, r.source]))("%s exports exactly one handler", (_name, source) => {
    // The guard checks above are per file; a second handler could skip them.
    expect(source.match(HANDLER)).toHaveLength(1);
  });

  it.each(routes.filter((r) => RATE_LIMITED.test(r.source)).map((r) => [r.name, r.source]))(
    "%s declares a named bucket",
    (_name, source) => {
      expect(source).toMatch(BUCKET);
    }
  );

  it("gives every rate-limited route its own bucket", () => {
    const buckets = routes.flatMap((r) => r.source.match(BUCKET)?.[1] ?? []);
    expect(new Set(buckets).size).toBe(buckets.length);
  });
});
