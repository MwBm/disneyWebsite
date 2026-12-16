-- Open-hour scoring for ForecastEvaluation (P3).
--
-- predictedHourly holds the 24 park-hour predictions of the ride-day (NULL
-- where no slot was predicted, e.g. before the park opens). The nightly
-- backfill scores them against the HourlyWait view's open hours:
--   maeHourlyOpen = mean |predicted - actual| over open hours with a prediction
--   maeDailyOpen  = |open-sample-weighted mean prediction - weighted actual|
-- Rows written before this migration keep NULL in all three; their existing
-- predictedAvgWait / actualAvgWait / mae columns are unchanged.
ALTER TABLE "ForecastEvaluation"
    ADD COLUMN "predictedHourly" DOUBLE PRECISION[],
    ADD COLUMN "maeHourlyOpen" DOUBLE PRECISION,
    ADD COLUMN "maeDailyOpen" DOUBLE PRECISION;
