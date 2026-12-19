import { NextRequest, NextResponse } from "next/server";

export const dynamic = "force-dynamic";

/**
 * Robust audio download handler for Trinetra/Vaakriti recordings.
 * Supports:
 * 1. Direct Supabase Storage URLs (.webm, .mp3, .wav)
 * 2. Proxy URLs (/api/recordings/proxy?url=...)
 * 3. Twilio recording URLs
 * 4. Sarvam recordings with proper auth headers
 */
export async function GET(request: NextRequest) {
  try {
    const searchParams = request.nextUrl.searchParams;
    let audioUrl = searchParams.get("url");
    const customFilename = searchParams.get("filename");

    if (!audioUrl) {
      return NextResponse.json({ error: "Missing audio url parameter" }, { status: 400 });
    }

    // Decode url
    let targetUrl = decodeURIComponent(audioUrl).trim();

    // Unwrap nested proxy URLs if passed (e.g. /api/recordings/proxy?url=https%3A%2F%2F...)
    if (targetUrl.includes("/api/recordings/proxy")) {
      try {
        const dummyBase = "http://localhost:3000";
        const parsedProxy = new URL(targetUrl.startsWith("/") ? `${dummyBase}${targetUrl}` : targetUrl);
        const nestedUrl = parsedProxy.searchParams.get("url");
        if (nestedUrl) {
          targetUrl = decodeURIComponent(nestedUrl).trim();
        }
      } catch (err) {
        console.warn("[Audio Download] Could not unwrap proxy URL:", err);
      }
    }

    // If targetUrl is still a relative path, resolve it against current request origin
    if (targetUrl.startsWith("/")) {
      targetUrl = `${request.nextUrl.origin}${targetUrl}`;
    }

    let fetchUrl = targetUrl;
    const headers: Record<string, string> = {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    };

    // Forward range header if present for partial content resumption
    const rangeHeader = request.headers.get("range");
    if (rangeHeader) {
      headers["Range"] = rangeHeader;
    }

    // Handle Sarvam Voice Agent Audio Recordings
    if (targetUrl.includes("sarvam.ai")) {
      const sarvamKey = process.env.SARVAM_WORKSPACE_API_KEY || 
        process.env.SARVAM_API_KEY || 
        process.env.SARVA_VOICE_AGENTS || 
        "sk_samvaad_werdeggz_BnUoezMCwoT5iHjhMKEVNipM";
      if (sarvamKey) {
        headers["X-API-Key"] = sarvamKey;
      }

      try {
        const parsedUrl = new URL(targetUrl);
        const orgId = parsedUrl.searchParams.get("org_id");
        const workspaceId = parsedUrl.searchParams.get("workspace_id");
        const appId = parsedUrl.searchParams.get("app_id");
        const interactionId = parsedUrl.searchParams.get("interaction_id");

        if (orgId && workspaceId && appId && interactionId) {
          fetchUrl = `https://apps.sarvam.ai/api/analytics/v1/${orgId}/${workspaceId}/${appId}/recordings/${interactionId}`;
        }
      } catch (parseErr) {
        console.warn("[Audio Download] Could not parse Sarvam URL parameters:", parseErr);
      }
    }

    // Fetch the audio stream from upstream
    let upstreamRes = await fetch(fetchUrl, { headers });

    // Fallback if transformed URL failed
    if (!upstreamRes.ok && fetchUrl !== targetUrl) {
      console.warn(`[Audio Download] Fetch to ${fetchUrl} failed (${upstreamRes.status}), trying original ${targetUrl}`);
      upstreamRes = await fetch(targetUrl, { headers });
    }

    if (!upstreamRes.ok) {
      console.error(`[Audio Download] Upstream fetch failed with status ${upstreamRes.status} for ${fetchUrl}`);
      return NextResponse.json(
        { error: `Upstream recording server returned status ${upstreamRes.status}` },
        { status: upstreamRes.status }
      );
    }

    // Determine correct Content-Type and extension
    let upstreamContentType = upstreamRes.headers.get("content-type") || "";
    let effectiveExt = "wav";

    if (
      upstreamContentType.includes("audio/webm") || 
      targetUrl.includes(".webm") || 
      fetchUrl.includes(".webm")
    ) {
      upstreamContentType = "audio/webm";
      effectiveExt = "webm";
    } else if (
      upstreamContentType.includes("audio/mpeg") || 
      upstreamContentType.includes("audio/mp3") || 
      targetUrl.includes(".mp3")
    ) {
      upstreamContentType = "audio/mpeg";
      effectiveExt = "mp3";
    } else if (
      upstreamContentType.includes("audio/wav") || 
      upstreamContentType.includes("audio/x-wav") || 
      targetUrl.includes(".wav")
    ) {
      upstreamContentType = "audio/wav";
      effectiveExt = "wav";
    } else if (!upstreamContentType) {
      upstreamContentType = "audio/webm";
      effectiveExt = "webm";
    }

    // Build clean download filename
    let finalFilename = customFilename || `call_recording_${Date.now()}.${effectiveExt}`;
    // Ensure filename extension matches detected audio type if standard
    if (finalFilename.endsWith(".wav") && effectiveExt === "webm") {
      finalFilename = finalFilename.replace(/\.wav$/i, ".webm");
    } else if (finalFilename.endsWith(".wav") && effectiveExt === "mp3") {
      finalFilename = finalFilename.replace(/\.wav$/i, ".mp3");
    }

    const responseHeaders = new Headers();
    responseHeaders.set("Content-Type", upstreamContentType);
    responseHeaders.set("Content-Disposition", `attachment; filename="${finalFilename}"`);
    responseHeaders.set("Accept-Ranges", "bytes");
    responseHeaders.set("Cache-Control", "public, max-age=86400, immutable");

    const contentLength = upstreamRes.headers.get("content-length");
    if (contentLength) {
      responseHeaders.set("Content-Length", contentLength);
    }

    const contentRange = upstreamRes.headers.get("content-range");
    if (contentRange) {
      responseHeaders.set("Content-Range", contentRange);
    }

    // Stream the body directly for high performance and low memory overhead
    return new NextResponse(upstreamRes.body, {
      status: upstreamRes.status,
      headers: responseHeaders,
    });
  } catch (err: any) {
    console.error("[Audio Download Exception]:", err);
    return NextResponse.json({ error: err.message || "Failed to download audio" }, { status: 500 });
  }
}
