-- Raw schedule values for each park date (26A). Nullable: rows synced before
-- this migration, and dates with no OPERATING entry, have none.
ALTER TABLE "DateContext" ADD COLUMN "openingTime" TIMESTAMP(3),
ADD COLUMN "closingTime" TIMESTAMP(3),
ADD COLUMN "llmpPriceCents" INTEGER;

-- Observed daily weather (23A), written by ml-service/weather.py.
CREATE TABLE "WeatherObservation" (
    "date" TIMESTAMP(3) NOT NULL,
    "tempHigh" DOUBLE PRECISION NOT NULL,
    "tempLow" DOUBLE PRECISION NOT NULL,
    "precipMm" DOUBLE PRECISION NOT NULL,
    "source" TEXT NOT NULL,
    "fetchedAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "WeatherObservation_pkey" PRIMARY KEY ("date")
);

-- Same lockdown as every other table: RLS on, no Data API privileges.
ALTER TABLE "WeatherObservation" ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    api_role text;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON "WeatherObservation" FROM %I', api_role);
        END IF;
    END LOOP;
END
$$;
