import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import Groq from "groq-sdk";
import { fetchLiveRides } from "@/lib/queue-times";
import { resolveDayForecast, type DayForecast } from "@/lib/forecast";
import { buildChatSystemPrompt } from "@/lib/groq";
import { rateLimitResponse, type RouteRateLimit } from "@/lib/rate-limit";
import { GROQ_CHAT_MODEL } from "@/lib/groq-models";
import { parkDateKey } from "@/lib/park-time";
import { DISNEYLAND_PARK_ID, isParkId, PARK_LABELS, type ParkId } from "@/lib/parks";
import { isValid, parseISO } from "date-fns";

/** This route spends money on every request, so it is metered per client. */
const RATE_LIMIT: RouteRateLimit = { bucket: "chat", limit: 10, windowMs: 60_000 };

function getGroqClient() {
  const apiKey = process.env.GROQ_API_KEY;

  if (!apiKey) {
    throw new Error("GROQ_API_KEY is required");
  }

  return new Groq({ apiKey });
}

const BodySchema = z.object({
  messages: z.array(
    z.object({
      role: z.enum(["user", "assistant"]),
      content: z.string().min(1).max(4000),
    })
  ).min(1).max(50),
  date: z
    .string()
    .regex(/^\d{4}-\d{2}-\d{2}$/)
    .refine((v) => isValid(parseISO(v)), { message: "Invalid date" })
    .optional(),
  // Optional so a browser still running the previous bundle keeps working;
  // it defaults the same way every GET route defaults a missing ?park.
  park: z.number().int().refine(isParkId, { message: "Invalid park" }).optional(),
});

/** Chat still answers from live waits when the forecast lookup fails. */
const UNAVAILABLE_DAY: DayForecast = { forecasts: [], crowdScore: null, source: "unavailable" };

export async function POST(req: NextRequest) {
  // Cheapest rejections first: config, then quota, then payload shape — none of
  // them should pay for the upstream fetches below.
  if (!process.env.GROQ_API_KEY) {
    return NextResponse.json(
      { error: "Chat is unavailable: GROQ_API_KEY is not configured" },
      { status: 503 }
    );
  }

  const limited = rateLimitResponse(req, RATE_LIMIT);
  if (limited) return limited;

  const body = await req.json().catch(() => null);
  const parsed = BodySchema.safeParse(body);

  if (!parsed.success) {
    return NextResponse.json(
      { error: parsed.error.flatten().fieldErrors },
      { status: 400 }
    );
  }

  const now = new Date();
  const visitDate = parsed.data.date ?? parkDateKey(now);
  const parkId = (parsed.data.park ?? DISNEYLAND_PARK_ID) as ParkId;
  const [liveRides, dayForecast] = await Promise.allSettled([
    fetchLiveRides(),
    resolveDayForecast(visitDate, parkId),
  ]);

  if (liveRides.status === "rejected") {
    console.error("chat live wait lookup failed", liveRides.reason);
  }
  if (dayForecast.status === "rejected") {
    console.error("chat forecast lookup failed", dayForecast.reason);
  }
  const day = dayForecast.status === "fulfilled" ? dayForecast.value : UNAVAILABLE_DAY;

  const systemPrompt = buildChatSystemPrompt({
    liveWaits: liveRides.status === "fulfilled" ? liveRides.value : [],
    crowdScore: day.crowdScore,
    now,
    parkName: PARK_LABELS[parkId],
    visitDate,
    visitForecasts: day.forecasts,
    visitForecastSource: day.source,
  });
  const groq = getGroqClient();

  const stream = await groq.chat.completions.create({
    model: GROQ_CHAT_MODEL,
    max_tokens: 600,
    stream: true,
    messages: [
      { role: "system", content: systemPrompt },
      ...parsed.data.messages,
    ],
  });

  const encoder = new TextEncoder();
  const readable = new ReadableStream({
    async start(controller) {
      try {
        for await (const chunk of stream) {
          const text = chunk.choices[0]?.delta?.content ?? "";
          if (text) controller.enqueue(encoder.encode(text));
        }
        controller.close();
      } catch (err) {
        // Must error() the stream, not close() it. A close() after a mid-stream
        // failure looks exactly like a complete response to the browser, so the
        // user silently reads a truncated answer as if it were finished.
        controller.error(err);
      }
    },
  });

  return new NextResponse(readable, {
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-cache",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
