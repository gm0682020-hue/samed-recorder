const MAX_SINGLE_UPLOAD_BYTES = 95 * 1024 * 1024;
const DRIVE_API = "https://www.googleapis.com/drive/v3";
const DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3";
const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";
const FOLDER_MIME = "application/vnd.google-apps.folder";

async function timingSafeEquals(provided, expected) {
  const encoder = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(provided)),
    crypto.subtle.digest("SHA-256", encoder.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

async function isAuthorized(request, env) {
  if (!env.SYNC_SECRET) return false;
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return false;
  const token = auth.slice(7).trim();
  if (!token) return false;
  return timingSafeEquals(token, env.SYNC_SECRET);
}

function isDriveConfigured(env) {
  return Boolean(
    env.GOOGLE_CLIENT_ID &&
      env.GOOGLE_CLIENT_SECRET &&
      env.GOOGLE_REFRESH_TOKEN &&
      env.DRIVE_ROOT_FOLDER_ID
  );
}

function decodeHeader(value) {
  if (!value) return "";
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function escapeDriveQueryValue(val) {
  return val.replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

async function getAccessToken(env) {
  const body = new URLSearchParams({
    client_id: env.GOOGLE_CLIENT_ID,
    client_secret: env.GOOGLE_CLIENT_SECRET,
    refresh_token: env.GOOGLE_REFRESH_TOKEN,
    grant_type: "refresh_token",
  });
  const resp = await fetch(GOOGLE_TOKEN_URL, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`OAuth token refresh failed (${resp.status}): ${errText.slice(0, 300)}`);
  }
  const data = await resp.json();
  if (!data.access_token) {
    throw new Error("OAuth response missing access_token");
  }
  return data.access_token;
}

async function findChild(accessToken, parentId, name, mimeType = null) {
  const clauses = [
    `name = '${escapeDriveQueryValue(name)}'`,
    `'${escapeDriveQueryValue(parentId)}' in parents`,
    "trashed = false",
  ];
  if (mimeType) {
    clauses.push(`mimeType = '${escapeDriveQueryValue(mimeType)}'`);
  }
  const url = new URL(`${DRIVE_API}/files`);
  url.searchParams.set("q", clauses.join(" and "));
  url.searchParams.set("fields", "files(id,name,mimeType,size)");
  url.searchParams.set("pageSize", "10");
  url.searchParams.set("supportsAllDrives", "true");
  url.searchParams.set("includeItemsFromAllDrives", "true");

  const resp = await fetch(url.toString(), {
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`Drive search failed (${resp.status}): ${errText.slice(0, 300)}`);
  }
  const data = await resp.json();
  return (data.files && data.files[0]) || null;
}

async function ensureFolderPath(accessToken, rootFolderId, folderPath) {
  const segments = (folderPath || "")
    .split("/")
    .map((s) => s.trim())
    .filter((s) => s && s !== "." && s !== "..");
  let currentId = rootFolderId;
  for (const segment of segments) {
    const existing = await findChild(accessToken, currentId, segment, FOLDER_MIME);
    if (existing) {
      currentId = existing.id;
      continue;
    }
    const resp = await fetch(`${DRIVE_API}/files?supportsAllDrives=true&fields=id,name`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        name: segment,
        mimeType: FOLDER_MIME,
        parents: [currentId],
      }),
    });
    if (!resp.ok) {
      const errText = await resp.text();
      throw new Error(`Drive mkdir '${segment}' failed (${resp.status}): ${errText.slice(0, 300)}`);
    }
    const created = await resp.json();
    currentId = created.id;
  }
  return currentId;
}

async function startResumableSession(accessToken, metadata, contentType, contentLength) {
  const headers = {
    Authorization: `Bearer ${accessToken}`,
    "Content-Type": "application/json; charset=UTF-8",
    "X-Upload-Content-Type": contentType || "application/octet-stream",
  };
  if (contentLength && Number.isFinite(Number(contentLength)) && Number(contentLength) > 0) {
    headers["X-Upload-Content-Length"] = String(contentLength);
  }
  const resp = await fetch(
    `${DRIVE_UPLOAD_API}/files?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,webViewLink`,
    {
      method: "POST",
      headers,
      body: JSON.stringify(metadata),
    }
  );
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`Resumable init failed (${resp.status}): ${errText.slice(0, 300)}`);
  }
  const uploadUrl = resp.headers.get("Location");
  if (!uploadUrl) {
    throw new Error("Drive resumable init missing Location header");
  }
  return uploadUrl;
}

async function handleUpload(request, env) {
  const fileName = decodeHeader(request.headers.get("X-File-Name")).trim();
  const folderPath = decodeHeader(request.headers.get("X-Folder-Path")).trim();
  const skipIfExists = request.headers.get("X-Skip-If-Exists") === "1";
  const contentType = request.headers.get("Content-Type") || "application/octet-stream";
  const contentLengthHeader = request.headers.get("Content-Length");
  const contentLength = contentLengthHeader ? Number(contentLengthHeader) : 0;

  if (!fileName) {
    return Response.json({ error: "Missing X-File-Name header" }, { status: 400 });
  }
  if (contentLength > MAX_SINGLE_UPLOAD_BYTES) {
    return Response.json(
      { error: "File exceeds single-request limit; use /resumable-init + /resumable-chunk", maxBytes: MAX_SINGLE_UPLOAD_BYTES },
      { status: 413 }
    );
  }
  if (!request.body) {
    return Response.json({ error: "Empty request body" }, { status: 400 });
  }

  const accessToken = await getAccessToken(env);
  const targetFolderId = await ensureFolderPath(accessToken, env.DRIVE_ROOT_FOLDER_ID, folderPath);

  if (skipIfExists) {
    const existing = await findChild(accessToken, targetFolderId, fileName);
    if (existing) {
      return Response.json({
        status: "skipped",
        reason: "already_exists",
        file: existing,
        folderId: targetFolderId,
      });
    }
  }

  const existingToReplace = await findChild(accessToken, targetFolderId, fileName);
  let uploadUrl;
  if (existingToReplace && !skipIfExists) {
    // Update existing file content in-place to avoid duplicates
    const headers = {
      Authorization: `Bearer ${accessToken}`,
      "Content-Type": "application/json; charset=UTF-8",
      "X-Upload-Content-Type": contentType,
    };
    if (contentLength > 0) headers["X-Upload-Content-Length"] = String(contentLength);
    const resp = await fetch(
      `${DRIVE_UPLOAD_API}/files/${encodeURIComponent(existingToReplace.id)}?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,webViewLink`,
      { method: "PATCH", headers, body: JSON.stringify({ name: fileName }) }
    );
    if (!resp.ok) {
      throw new Error(`Resumable update init failed (${resp.status}): ${(await resp.text()).slice(0, 300)}`);
    }
    uploadUrl = resp.headers.get("Location");
  } else {
    uploadUrl = await startResumableSession(
      accessToken,
      { name: fileName, parents: [targetFolderId] },
      contentType,
      contentLength
    );
  }

  const putHeaders = { "Content-Type": contentType };
  if (contentLength > 0) {
    putHeaders["Content-Length"] = String(contentLength);
  }
  const uploadResp = await fetch(uploadUrl, {
    method: "PUT",
    headers: putHeaders,
    body: request.body,
  });

  if (!uploadResp.ok) {
    const errText = await uploadResp.text();
    throw new Error(`Drive stream upload failed (${uploadResp.status}): ${errText.slice(0, 400)}`);
  }
  const file = await uploadResp.json();
  console.log(JSON.stringify({ message: "uploaded_file", name: fileName, folderPath, size: file.size, id: file.id }));
  return Response.json({ status: "uploaded", file, folderId: targetFolderId });
}

async function handleResumableInit(request, env) {
  const payload = await request.json();
  const fileName = String(payload.fileName || "").trim();
  const folderPath = String(payload.folderPath || "").trim();
  const contentType = String(payload.contentType || "application/octet-stream");
  const totalSize = Number(payload.totalSize || 0);
  if (!fileName || !Number.isFinite(totalSize) || totalSize <= 0) {
    return Response.json({ error: "fileName and positive totalSize are required" }, { status: 400 });
  }
  const accessToken = await getAccessToken(env);
  const targetFolderId = await ensureFolderPath(accessToken, env.DRIVE_ROOT_FOLDER_ID, folderPath);
  const uploadUrl = await startResumableSession(
    accessToken,
    { name: fileName, parents: [targetFolderId] },
    contentType,
    totalSize
  );
  return Response.json({ status: "ready", uploadUrl, folderId: targetFolderId });
}

async function handleResumableChunk(request) {
  const targetUrl = decodeHeader(request.headers.get("X-Upload-Url"));
  const contentRange = request.headers.get("Content-Range");
  const contentType = request.headers.get("Content-Type") || "application/octet-stream";
  if (!targetUrl.startsWith("https://www.googleapis.com/upload/drive/v3/")) {
    return Response.json({ error: "Invalid X-Upload-Url" }, { status: 400 });
  }
  if (!contentRange) {
    return Response.json({ error: "Missing Content-Range header" }, { status: 400 });
  }
  const headers = {
    "Content-Type": contentType,
    "Content-Range": contentRange,
  };
  const len = request.headers.get("Content-Length");
  if (len) headers["Content-Length"] = len;

  const resp = await fetch(targetUrl, {
    method: "PUT",
    headers,
    body: request.body,
  });
  const text = await resp.text();
  return new Response(text || "{}", {
    status: resp.status,
    headers: {
      "Content-Type": resp.headers.get("Content-Type") || "application/json",
      ...(resp.headers.get("Range") ? { Range: resp.headers.get("Range") } : {}),
    },
  });
}

async function handleList(request, env) {
  const url = new URL(request.url);
  const folderPath = url.searchParams.get("folderPath") || "";
  const accessToken = await getAccessToken(env);
  const folderId = await ensureFolderPath(accessToken, env.DRIVE_ROOT_FOLDER_ID, folderPath);

  const apiUrl = new URL(`${DRIVE_API}/files`);
  apiUrl.searchParams.set("q", `'${escapeDriveQueryValue(folderId)}' in parents and trashed = false`);
  apiUrl.searchParams.set("fields", "files(id,name,mimeType,size,modifiedTime)");
  apiUrl.searchParams.set("pageSize", "200");
  apiUrl.searchParams.set("supportsAllDrives", "true");
  apiUrl.searchParams.set("includeItemsFromAllDrives", "true");

  const resp = await fetch(apiUrl.toString(), {
    headers: { Authorization: `Bearer ${accessToken}` },
  });
  if (!resp.ok) {
    throw new Error(`Drive list failed (${resp.status}): ${(await resp.text()).slice(0, 300)}`);
  }
  const data = await resp.json();
  return Response.json({ folderId, folderPath, files: data.files || [] });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/privacy")) {
        const isPrivacy = url.pathname === "/privacy";
        const body = isPrivacy
          ? `<!doctype html><html><head><meta charset="utf-8"><title>Samed Sync Privacy Policy</title></head><body style="font-family:sans-serif;max-width:720px;margin:40px auto;line-height:1.6"><h1>Privacy Policy — Samed Sync</h1><p>Samed Sync is a private personal automation tool used by its owner to archive university lectures, handouts, and notes to their own Google Drive folder.</p><p>No data is shared with third parties, sold, or retained on external services. OAuth tokens are stored exclusively as encrypted Cloudflare Worker secrets and in a private server configuration file (chmod 600).</p><p>Contact: owner@example.com</p></body></html>`
          : `<!doctype html><html><head><meta charset="utf-8"><title>Samed Sync</title></head><body style="font-family:sans-serif;max-width:720px;margin:40px auto;line-height:1.6"><h1>Samed Sync</h1><p>Private Google Drive upload bridge for personal university class archiving.</p><p><a href="/privacy">Privacy Policy</a> · <a href="/health">Health</a></p></body></html>`;
        return new Response(body, { headers: { "Content-Type": "text/html; charset=utf-8" } });
      }

      if (request.method === "GET" && url.pathname === "/health") {
        return Response.json({
          ok: true,
          service: "samed-sync",
          driveConfigured: isDriveConfigured(env),
          rootFolderId: env.DRIVE_ROOT_FOLDER_ID || null,
          maxSingleUploadBytes: MAX_SINGLE_UPLOAD_BYTES,
        });
      }

      if (!(await isAuthorized(request, env))) {
        return Response.json({ error: "Unauthorized" }, { status: 401 });
      }

      if (!isDriveConfigured(env)) {
        return Response.json(
          { error: "Google OAuth secrets not configured on Worker (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN)" },
          { status: 503 }
        );
      }

      if (request.method === "POST" && url.pathname === "/upload") {
        return await handleUpload(request, env);
      }
      if (request.method === "POST" && url.pathname === "/folder") {
        const payload = await request.json();
        const accessToken = await getAccessToken(env);
        const folderId = await ensureFolderPath(accessToken, env.DRIVE_ROOT_FOLDER_ID, String(payload.folderPath || ""));
        return Response.json({ folderId, folderPath: payload.folderPath || "" });
      }
      if (request.method === "POST" && url.pathname === "/resumable-init") {
        return await handleResumableInit(request, env);
      }
      if (request.method === "PUT" && url.pathname === "/resumable-chunk") {
        return await handleResumableChunk(request);
      }
      if (request.method === "GET" && url.pathname === "/list") {
        return await handleList(request, env);
      }

      return Response.json({ error: "Not found" }, { status: 404 });
    } catch (error) {
      const message = error instanceof Error ? error.message : "Unknown error";
      console.error(JSON.stringify({ message: "samed_sync_error", path: url.pathname, error: message }));
      return Response.json({ error: message }, { status: 500 });
    }
  },
};
