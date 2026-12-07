-- One definition of "the wait in a park hour", read by forecast evaluation and
-- the backtest (and, from the P3 feature rewrite, by training and lag lookups).
--
-- Raw 30-minute WaitTimeRecord rows are grouped exactly as archive.py buckets
-- them: by park, ride, Pacific date and Pacific hour. HourlyWaitSummary rows
-- are those buckets after archiving. archive.py moves a row between the two
-- in one statement and never splits an hour, so the union neither overlaps nor
-- gaps, and archiving never changes what this view returns
-- (ml-service/tests/integration/test_hourly_wait_db.py checks that).
--
-- "avgWait" averages open samples only and is NULL for an hour with no open
-- sample. A closed ride is not a zero-minute wait.
--
-- security_invoker: a plain view runs with its owner's privileges, and
-- production's postgres owns it and bypasses row-level security. With
-- security_invoker the caller's own grants and RLS on the base tables apply.

CREATE VIEW "HourlyWait" WITH (security_invoker = true) AS
SELECT
    "parkId",
    "rideId",
    ("windowedAt" AT TIME ZONE 'UTC' AT TIME ZONE 'America/Los_Angeles')::date                AS "parkDate",
    EXTRACT(HOUR FROM ("windowedAt" AT TIME ZONE 'UTC' AT TIME ZONE 'America/Los_Angeles'))::int AS hour,
    (AVG("waitTime") FILTER (WHERE "isOpen"))::float                                          AS "avgWait",
    (COUNT(*) FILTER (WHERE "isOpen"))::int                                                   AS "openSampleCount",
    COUNT(*)::int                                                                             AS "sampleCount",
    BOOL_OR("isOpen")                                                                         AS "isOpen"
FROM "WaitTimeRecord"
GROUP BY 1, 2, 3, 4
UNION ALL
SELECT
    "parkId",
    "rideId",
    date::date                                                AS "parkDate",
    hour,
    CASE WHEN "openSampleCount" > 0 THEN "avgWait" END        AS "avgWait",
    "openSampleCount",
    "sampleCount",
    "isOpen"
FROM "HourlyWaitSummary";

-- The Data API lockdown already revoked default privileges for objects created
-- later; revoke explicitly as well, so this view never depends on that alone.
DO $$
DECLARE
    api_role text;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON "HourlyWait" FROM %I', api_role);
        END IF;
    END LOOP;
END
$$;
