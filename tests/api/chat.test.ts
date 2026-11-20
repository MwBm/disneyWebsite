import { NextRequest } from "next/server";
import { POST } from "@/app/api/chat/route";
import { _resetRateLimits } from "@/lib/rate-limit";
import * as forecast from "@/lib/forecast";
import * as queueTimes from "@/lib/queue-times";

const mockCreate = jest.fn();

jest.mock("groq-sdk", () => ({
  __esModule: true,
  default: jest.fn().mockImplementation(() => ({
    chat: { completions: { create: mockCreate } },
  })),
}));

jest.mock("@/lib/forecast", () => ({ resolveDayForecast: jest.fn() }));
jest.mock("@/lib/queue-times", () => ({ fetchLiveRides: jest.fn() }));

const mockResolveDay = forecast.resolveDayForecast as jest.Mock;
const mockLiveRides = queueTimes.fetchLiveRides as jest.Mock;

function streamResponse(text: string) {
  return {
    async *[Symbol.asyncIterator]() {
      yield { choices: [{ delta: { content: text } }] };
    },
  };
}

function request(body: unknown) {
  return new NextRequest("http://localhost/api/chat", {
    method: "POST",
    body: JSON.stringify(body),
    headers: { "Content-Type": "application/json" },
  });
}

describe("chat route — selected trip date", () => {
  const originalKey = process.env.GROQ_API_KEY;

  beforeEach(() => {
    process.env.GROQ_API_KEY = "test-key";
    _resetRateLimits();
    jest.clearAllMocks();
    mockLiveRides.mockResolvedValue([{ name: "Matterhorn", waitTime: 35, isOpen: true }]);
    mockResolveDay.mockResolvedValue({
      forecasts: [{ rideName: "Space Mountain", landName: "Tomorrowland", avgWait: 45, peakWait: 75 }],
      crowdScore: 81,
      source: "ml",
    });
    mockCreate.mockResolvedValue(streamResponse("A useful answer."));
  });

  afterAll(() => {
    if (originalKey === undefined) delete process.env.GROQ_API_KEY;
    else process.env.GROQ_API_KEY = originalKey;
  });

  it("queries and supplies ML context for the requested future date", async () => {
    const response = await POST(request({
      date: "2026-07-04",
      messages: [{ role: "user", content: "How should we plan the day?" }],
    }));

    expect(await response.text()).toBe("A useful answer.");
    expect(mockResolveDay).toHaveBeenCalledWith("2026-07-04", 16);

    const prompt = mockCreate.mock.calls[0][0].messages[0].content as string;
    expect(prompt).toContain("Selected visit date: Saturday, July 4, 2026");
    expect(prompt).toContain("ML predictions for the selected date");
    expect(prompt).toContain("Selected-date crowd score: 81/100");
  });

  it("falls back to historical per-ride context for a date outside the ML window", async () => {
    mockResolveDay.mockResolvedValue({
      forecasts: [{ rideName: "Matterhorn", landName: "Fantasyland", avgWait: 50, peakWait: 80 }],
      crowdScore: 55,
      source: "historical",
    });

    const response = await POST(request({
      date: "2027-01-01",
      messages: [{ role: "user", content: "Is this date busy?" }],
    }));

    await response.text();
    const prompt = mockCreate.mock.calls[0][0].messages[0].content as string;
    expect(prompt).toContain("historical same-weekday averages for the selected date");
    expect(prompt).toContain("Matterhorn (Fantasyland): avg ~50 min, peak ~80 min");
  });

  it("rejects impossible dates before querying data sources", async () => {
    const response = await POST(request({
      date: "2026-02-31",
      messages: [{ role: "user", content: "test" }],
    }));

    expect(response.status).toBe(400);
    expect(mockResolveDay).not.toHaveBeenCalled();
  });
});

describe("chat route — selected park", () => {
  beforeEach(() => {
    process.env.GROQ_API_KEY = "test-key";
    _resetRateLimits();
    jest.clearAllMocks();
    mockLiveRides.mockResolvedValue([]);
    mockResolveDay.mockResolvedValue({ forecasts: [], crowdScore: null, source: "unavailable" });
    mockCreate.mockResolvedValue(streamResponse("ok"));
  });

  async function promptFor(body: Record<string, unknown>) {
    const response = await POST(request({ messages: [{ role: "user", content: "hi" }], ...body }));
    await response.text();
    return mockCreate.mock.calls[0][0].messages[0].content as string;
  }

  it("resolves the selected date for Disney California Adventure", async () => {
    const prompt = await promptFor({ date: "2026-07-04", park: 17 });

    expect(mockResolveDay).toHaveBeenCalledWith("2026-07-04", 17);
    expect(prompt).toContain("Selected park: Disney California Adventure");
  });

  it("defaults a missing park to Disneyland, matching the GET routes", async () => {
    const prompt = await promptFor({ date: "2026-07-04" });

    expect(mockResolveDay).toHaveBeenCalledWith("2026-07-04", 16);
    expect(prompt).toContain("Selected park: Disneyland");
  });

  it.each([99, "17", 16.5, null])("rejects park %p before querying", async (park) => {
    const response = await POST(request({ messages: [{ role: "user", content: "hi" }], park }));

    expect(response.status).toBe(400);
    expect(mockResolveDay).not.toHaveBeenCalled();
    expect(mockCreate).not.toHaveBeenCalled();
  });
});

describe("chat route — degraded data sources", () => {
  beforeEach(() => {
    process.env.GROQ_API_KEY = "test-key";
    _resetRateLimits();
    jest.clearAllMocks();
    jest.spyOn(console, "error").mockImplementation(() => {});
    mockLiveRides.mockResolvedValue([{ name: "Matterhorn", waitTime: 35, isOpen: true }]);
    mockResolveDay.mockResolvedValue({ forecasts: [], crowdScore: null, source: "unavailable" });
    mockCreate.mockResolvedValue(streamResponse("ok"));
  });

  async function prompt() {
    const response = await POST(request({ date: "2026-07-04", messages: [{ role: "user", content: "hi" }] }));
    expect(response.status).toBe(200);
    await response.text();
    return mockCreate.mock.calls[0][0].messages[0].content as string;
  }

  it("still answers from live waits when the forecast lookup fails", async () => {
    mockResolveDay.mockRejectedValue(new Error("db down"));

    const text = await prompt();
    expect(text).toContain("no date-specific wait forecast is available");
    expect(text).toContain("Selected-date crowd score: N/A/100");
    expect(text).toContain("Matterhorn: 35 min");
    expect(console.error).toHaveBeenCalledWith("chat forecast lookup failed", expect.any(Error));
  });

  it("still answers from the forecast when live waits fail", async () => {
    mockLiveRides.mockRejectedValue(new Error("queue-times down"));
    mockResolveDay.mockResolvedValue({
      forecasts: [{ rideName: "Space Mountain", landName: "Tomorrowland", avgWait: 45, peakWait: 75 }],
      crowdScore: 70,
      source: "ml",
    });

    const text = await prompt();
    expect(text).toContain("Space Mountain (Tomorrowland): avg ~45 min, peak ~75 min");
    expect(text).not.toContain("Matterhorn");
    expect(console.error).toHaveBeenCalledWith("chat live wait lookup failed", expect.any(Error));
  });
});
