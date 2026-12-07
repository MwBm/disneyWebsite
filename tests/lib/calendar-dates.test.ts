import { readFileSync, writeFileSync } from "fs";
import path from "path";
import {
  CALENDAR_DATES_FIRST_YEAR,
  CALENDAR_DATES_LAST_YEAR,
  buildCalendarDates,
  isHolidayDate,
  isSchoolBreakDate,
} from "@/lib/calendar";

const FILE = path.join(__dirname, "../../src/lib/calendar-dates.json");

function render(): string {
  return JSON.stringify(buildCalendarDates(CALENDAR_DATES_FIRST_YEAR, CALENDAR_DATES_LAST_YEAR), null, 1) + "\n";
}

describe("calendar-dates.json", () => {
  // `npm run calendar:dates` sets this to rewrite the file instead of checking it.
  if (process.env.UPDATE_CALENDAR_DATES === "1") {
    it("is regenerated", () => {
      writeFileSync(FILE, render());
    });
    return;
  }

  it("matches the rules in calendar.ts (run `npm run calendar:dates` after changing them)", () => {
    expect(readFileSync(FILE, "utf8")).toBe(render());
  });
});

describe("buildCalendarDates", () => {
  it("lists exactly the days the predicates accept, in order", () => {
    const { holidays, schoolBreaks } = buildCalendarDates(2026, 2026);

    expect(holidays).toContain("2026-11-26"); // Thanksgiving
    expect(holidays).toContain("2026-04-05"); // Easter Sunday
    expect(holidays).not.toContain("2026-11-27");
    expect(schoolBreaks).toContain("2026-11-27"); // Thanksgiving week
    expect(schoolBreaks).not.toContain("2026-11-24");
    expect([...holidays].sort()).toEqual(holidays);
    expect(holidays.every((d) => isHolidayDate(new Date(`${d}T00:00:00Z`)))).toBe(true);
    expect(schoolBreaks.every((d) => isSchoolBreakDate(new Date(`${d}T00:00:00Z`)))).toBe(true);
  });

  it("covers every day of the range, leap days included", () => {
    const { schoolBreaks } = buildCalendarDates(2024, 2024);
    // Feb 29 is not a break day, but Dec 31 of a leap year is still reached.
    expect(schoolBreaks.at(-1)).toBe("2024-12-31");
    expect(schoolBreaks.filter((d) => d.startsWith("2024-07"))).toHaveLength(31);
  });

  it("records its year range", () => {
    expect(buildCalendarDates(2030, 2031)).toMatchObject({ firstYear: 2030, lastYear: 2031 });
  });

  it.each([
    [2026, 2025],
    [2026.5, 2027],
    [Number.NaN, 2027],
  ])("rejects the range %p..%p", (first, last) => {
    expect(() => buildCalendarDates(first, last)).toThrow("bad year range");
  });
});
