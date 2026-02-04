import { serve } from "https://deno.land/std@0.224.0/http/server.ts";
import { createClient } from "npm:@supabase/supabase-js@2";

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type, x-app-secret",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

async function fetchBytes(url: string): Promise<Uint8Array> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`Could not fetch (${r.status}): ${url}`);
  const ab = await r.arrayBuffer();
  return new Uint8Array(ab);
}

serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });
  if (req.method !== "POST") return json({ error: "Use POST" }, 405);

  // App auth
  const appSecret = Deno.env.get("APP_SHARED_SECRET");
  if (!appSecret) return json({ error: "Missing APP_SHARED_SECRET" }, 500);
  if (req.headers.get("x-app-secret") !== appSecret) return json({ error: "Unauthorized" }, 401);

  const supabase = createClient(
    Deno.env.get("SUPABASE_URL")!,
    Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  );

  try {
    const body = await req.json();
    const manualUrl = body.manualUrl as string;
    const easaUrl = body.easaUrl as string;
    const checklistUrl = body.checklistUrl as string;

    if (!manualUrl || !easaUrl || !checklistUrl) {
      return json({ error: "manualUrl, easaUrl, checklistUrl are required" }, 400);
    }

    // 1) Copy files into Supabase bucket "uploads"
    const jobId = crypto.randomUUID();
    const prefix = `jobs/${jobId}`;

    async function copyToUploadBucket(sourceUrl: string, filename: string) {
      const bytes = await fetchBytes(sourceUrl);
      const path = `${prefix}/${filename}`;
      const up = await supabase.storage.from("uploads").upload(path, bytes, { upsert: true });
      if (up.error) throw new Error(`Upload failed (${filename}): ${up.error.message}`);
      return path;
    }

    const manual_path = await copyToUploadBucket(manualUrl, "manual.pdf");
    const easa_path = await copyToUploadBucket(easaUrl, "easa.pdf");
    const checklist_path = await copyToUploadBucket(checklistUrl, "checklist.pdf");

    // 2) Insert job row
    const ins = await supabase.from("jobs").insert({
      id: jobId,
      status: "queued",
      manual_path,
      easa_path,
      checklist_path,
    });

    if (ins.error) throw new Error(`DB insert failed: ${ins.error.message}`);

    // 3) Ping worker (fire-and-forget)
    const workerUrl = Deno.env.get("WORKER_URL");
    const workerSecret = Deno.env.get("WORKER_SHARED_SECRET");
    if (!workerUrl || !workerSecret) {
      // Still return jobId; you can run worker polling later.
      return json({ jobId, status: "queued", note: "WORKER_URL/SECRET not set yet" }, 200);
    }

    fetch(`${workerUrl}/run-job`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-worker-secret": workerSecret },
      body: JSON.stringify({ jobId }),
    }).catch(() => { /* ignore */ });

    return json({ jobId, status: "queued" }, 200);
  } catch (e) {
    return json({ error: (e as Error).message }, 500);
  }
});
