-- Drop schema left behind by the removed Groq crowd adjuster.
--
-- Nothing in src/ or ml-service/ reads or writes the legacy "Prediction"
-- table or the four DateContext groq* columns. Accuracy is computed from
-- DailyForecast x WaitTimeRecord, and crowd scores come only from
-- ParkDayForecast.
--
-- IRREVERSIBLE: this deletes any data still in these objects. Back up the
-- production database before `prisma migrate deploy`.

-- Dropping the table also drops its indexes, its foreign key to DateContext
-- and its "skip_excluded_prediction" trigger.
DROP TABLE IF EXISTS "Prediction";

-- Only the Prediction trigger used this function.
DROP FUNCTION IF EXISTS "skip_excluded_legacy_prediction"();

ALTER TABLE "DateContext"
  DROP COLUMN IF EXISTS "groqDowEstimate",
  DROP COLUMN IF EXISTS "groqAdjustment",
  DROP COLUMN IF EXISTS "groqReasoning",
  DROP COLUMN IF EXISTS "groqAdjustedAt";
