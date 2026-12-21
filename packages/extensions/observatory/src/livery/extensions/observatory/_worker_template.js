const DEFAULT_CLIENT_ID = __OBS_OAUTH_CLIENT_ID__;
const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
};

function jsonResp(payload, status) {
  return new Response(JSON.stringify(payload), { status, headers: JSON_HEADERS });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/api/oauth/token") {
      if (url.pathname.startsWith("/api/")) {
        return jsonResp({ error: "not found" }, 404);
      }
      return env.ASSETS.fetch(request);
    }
    if (request.method !== "POST") {
      return new Response(JSON.stringify({ error: "method not allowed" }), {
        status: 405,
        headers: { ...JSON_HEADERS, Allow: "POST" },
      });
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) {
      return jsonResp({ error: "cross-origin request refused" }, 403);
    }
    const secSite = request.headers.get("Sec-Fetch-Site");
    if (secSite && secSite !== "same-origin" && secSite !== "none") {
      return jsonResp({ error: "cross-site request refused" }, 403);
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResp({ error: "invalid JSON body" }, 400);
    }
    const code = body && typeof body.code === "string" ? body.code.trim() : "";
    if (!code || code.length > 256) {
      return jsonResp({ error: "missing or invalid OAuth code" }, 400);
    }
    const clientId = String(env.GITHUB_OAUTH_CLIENT_ID || DEFAULT_CLIENT_ID || "").trim();
    const clientSecret = String(env.GITHUB_OAUTH_CLIENT_SECRET || "").trim();
    if (!clientId || !clientSecret) {
      return jsonResp(
        { error: "GITHUB_OAUTH_CLIENT_SECRET is not configured on this Worker" },
        503
      );
    }
    const forgeBase = String(env.GITHUB_BASE_URL || "https://github.com").replace(/\/+$/, "");
    let upstream;
    try {
      upstream = await fetch(`${forgeBase}/login/oauth/access_token`, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "User-Agent": "livery-observatory-worker/0.1",
        },
        body: JSON.stringify({ client_id: clientId, client_secret: clientSecret, code }),
      });
    } catch {
      return jsonResp({ error: "failed to reach GitHub OAuth endpoint" }, 502);
    }
    let payload;
    try {
      payload = await upstream.json();
    } catch {
      return jsonResp({ error: `GitHub OAuth returned HTTP ${upstream.status}` }, 502);
    }
    if (
      !upstream.ok ||
      !payload ||
      typeof payload.access_token !== "string" ||
      !payload.access_token
    ) {
      const errCode =
        payload && typeof payload.error === "string"
          ? payload.error
          : `http_${upstream.status}`;
      console.error(
        JSON.stringify({
          event: "oauth_exchange_failed",
          error: errCode,
          status: upstream.status,
        })
      );
      return jsonResp(
        {
          error:
            (payload && (payload.error_description || payload.error)) ||
            "OAuth token exchange failed",
        },
        400
      );
    }
    return jsonResp(
      {
        access_token: payload.access_token,
        token_type: typeof payload.token_type === "string" ? payload.token_type : "bearer",
        scope: typeof payload.scope === "string" ? payload.scope : "",
      },
      200
    );
  },
};
