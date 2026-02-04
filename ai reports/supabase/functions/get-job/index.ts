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

serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });
  if (req.method !== "POST") return json({ error: "Use POST" }, 405);

  const appSecret = Deno.env.get("APP_SHARED_SECRET");
  if (!appSecret) return json({ error: "Missing APP_SHARED_SECRET" }, 500);
  if (req.headers.get("x-app-secret") !== appSecret) return json({ error: "Unauthorized" }, 401);

  const supabase = createClient(
    Deno.env.get("SUPABASE_URL")!,
    Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  );

  try {
    const body = await req.json();
    const jobId = body.jobId as string;
    if (!jobId) return json({ error: "jobId required" }, 400);

    const q = await supabase.from("jobs")
      .select("id,status,short_summary,report_signed_url,error_message,created_at,updated_at")
      .eq("id", jobId)
      .single();

    if (q.error) return json({ error: q.error.message }, 404);
    return json(q.data, 200);
  } catch (e) {
    return json({ error: (e as Error).message }, 500);
  }
});
