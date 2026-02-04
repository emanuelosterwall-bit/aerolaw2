/// <reference types="npm:@types/node" />

import { serve } from "https://deno.land/std@0.224.0/http/server.ts";
import { createClient } from "npm:@supabase/supabase-js@2";

// PDF text extraction (pdf.js)
import * as pdfjsLib from "npm:pdfjs-dist@4.6.82/legacy/build/pdf.mjs";

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers":
    "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

type GenerateReportRequest = {
  manualUrl: string;
  easaUrl: string;
  checklistUrl: string;
  language?: string; // "en" eller "sv"
  title?: string;
};


function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

function htmlEscape(s: string) {
  return s
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

async function fetchBytes(
  url: string,
): Promise<{ bytes: Uint8Array; contentType: string | null }> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`Kunde inte hämta fil (${r.status}): ${url}`);
  const ct = r.headers.get("content-type");
  const ab = await r.arrayBuffer();
  return { bytes: new Uint8Array(ab), contentType: ct };
}

async function pdfToText(pdfBytes: Uint8Array): Promise<string> {
  const loadingTask = pdfjsLib.getDocument({ data: pdfBytes });
  const pdf = await loadingTask.promise;

  let out = "";
  for (let i = 1; i <= pdf.numPages; i++) {
    const page = await pdf.getPage(i);
    const content = await page.getTextContent();
    const strings = content.items
      .map((it: any) => (typeof it?.str === "string" ? it.str : ""))
      .filter(Boolean);
    out += strings.join(" ") + "\n\n";
  }
  return out.trim();
}

function guessIsPdf(url: string, contentType: string | null) {
  if (contentType?.toLowerCase().includes("application/pdf")) return true;
  return url.toLowerCase().endsWith(".pdf");
}

function guessIsText(url: string, contentType: string | null) {
  if (contentType?.toLowerCase().includes("text/plain")) return true;
  return url.toLowerCase().endsWith(".txt");
}

async function callOpenAIReport(params: {
  openaiKey: string;
  language: string;
  reportType: string;
  title: string;
  sourceText: string;
}): Promise<{ htmlBody: string; shortSummary: string }> {
  const { openaiKey, language, reportType, title, sourceText } = params;

  const resp = await fetch("https://api.openai.com/v1/responses", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${openaiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: "gpt-4.1-mini",
      input: [
        {
          role: "system",
          content:
            `Du är en expert på att skriva professionella rapporter. ` +
            `Returnera ALLTID resultatet som ett JSON-objekt med exakt två fält: ` +
            `"shortSummary" (max 2 meningar) och "htmlBody" (HTML-fragment med rubriker/listor). ` +
            `Skriv på språket: ${language}. ` +
            `Svara med ENBART JSON, inga extra tecken.`,
        },
        {
          role: "user",
          content:
            `Titel: ${title}\n` +
            `Rapporttyp: ${reportType}\n\n` +
            `Underlag:\n` +
            sourceText,
        },
      ],
      text: { format: { type: "json_object" } },
    }),
  });

  if (!resp.ok) {
    const err = await resp.text();
    throw new Error(`OpenAI fel (${resp.status}): ${err}`);
  }

  const data = await resp.json();

  // ✅ Robust extraktion av text ur Responses API
  let outText = "";
  try {
    const out = Array.isArray(data?.output) ? data.output : [];
    const msg = out.find((x: any) => x?.type === "message");
    const content = Array.isArray(msg?.content) ? msg.content : [];
    const textItem = content.find((c: any) => c?.type === "output_text");
    outText = typeof textItem?.text === "string" ? textItem.text : "";
  } catch {
    outText = "";
  }

  // Fallback om formatet ändras
  if (!outText) {
    outText = typeof data?.output_text === "string" ? data.output_text : JSON.stringify(data);
  }

  let parsed: any;
  try {
    parsed = JSON.parse(outText);
  } catch {
    parsed = { shortSummary: "Rapport skapad.", htmlBody: `<pre>${htmlEscape(outText)}</pre>` };
  }

  const htmlBody =
    typeof parsed?.htmlBody === "string" ? parsed.htmlBody : `<pre>${htmlEscape(outText)}</pre>`;
  const shortSummary =
    typeof parsed?.shortSummary === "string" ? parsed.shortSummary : "Rapport skapad.";

  return { htmlBody, shortSummary };
}


async function htmlToPdfViaPDFShift(
  pdfShiftKey: string,
  html: string,
): Promise<Uint8Array> {
  const r = await fetch("https://api.pdfshift.io/v3/convert/pdf", {
    method: "POST",
    headers: {
      "X-API-Key": pdfShiftKey,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      source: html,
    }),
  });

  if (!r.ok) {
    const err = await r.text();
    throw new Error(`PDFShift fel (${r.status}): ${err}`);
  }

  const ab = await r.arrayBuffer();
  return new Uint8Array(ab);
}

serve(async (req) => {
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: corsHeaders });
  }
  if (req.method !== "POST") {
    return jsonResponse({ error: "Use POST" }, 405);
  }
  const APP_SHARED_SECRET = Deno.env.get("APP_SHARED_SECRET");
  if (!APP_SHARED_SECRET) {
    return jsonResponse({ error: "Missing APP_SHARED_SECRET secret" }, 500);
  }

  const provided = req.headers.get("x-app-secret");
  if (!provided || provided !== APP_SHARED_SECRET) {
    return jsonResponse({ error: "Unauthorized" }, 401);
  }
  try {
    const OPENAI_API_KEY = Deno.env.get("OPENAI_API_KEY");
    const PDFSHIFT_API_KEY = Deno.env.get("PDFSHIFT_API_KEY");

    if (!OPENAI_API_KEY) {
      return jsonResponse({ error: "Missing OPENAI_API_KEY secret" }, 500);
    }
    if (!PDFSHIFT_API_KEY) {
      return jsonResponse({ error: "Missing PDFSHIFT_API_KEY secret" }, 500);
    }

    const body = (await req.json()) as GenerateReportRequest;

    const manualUrl = body.manualUrl;
const easaUrl = body.easaUrl;
const checklistUrl = body.checklistUrl;

if (!manualUrl || !easaUrl || !checklistUrl) {
  return jsonResponse(
    { error: "manualUrl, easaUrl, checklistUrl are required" },
    400,
  );
}

const language = body.language ?? "en";
const title = body.title ?? "EASA Compliance Review";

const supabaseAdmin = createClient(
  Deno.env.get("SUPABASE_URL")!,
  Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
);

async function loadDocText(url: string): Promise<string> {
  const { bytes, contentType } = await fetchBytes(url);

  if (guessIsText(url, contentType)) {
    return new TextDecoder().decode(bytes);
  } else if (guessIsPdf(url, contentType)) {
    const extracted = await pdfToText(bytes);
    return extracted || "[PDF contained no extractable text layer]";
  }
  return `[Unsupported file type: ${url}]`;
}

const manualText = await loadDocText(manualUrl);
const easaText = await loadDocText(easaUrl);
const checklistText = await loadDocText(checklistUrl);

let combinedText =
  `=== MANUAL ===\n${manualText}\n\n` +
  `=== EASA EASY ACCESS ===\n${easaText}\n\n` +
  `=== CHECKLIST ===\n${checklistText}\n`;

// Skydd mot extremt långa underlag
const MAX_CHARS = 200_000;
if (combinedText.length > MAX_CHARS) {
  combinedText =
    combinedText.slice(0, MAX_CHARS) + "\n\n[TRUNCATED: input too long]";
}


    // 2) Skapa rapportinnehåll via OpenAI
    const { htmlBody, shortSummary } = await callOpenAIReport({
  openaiKey: OPENAI_API_KEY,
  language,
  reportType: "easa_compliance",
  title,
  sourceText: combinedText,
});


    // 3) Wrapa HTML snyggt
    const now = new Date().toISOString().slice(0, 10);
    const fullHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>${htmlEscape(title)}</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 40px; color: #111; }
    h1 { margin: 0 0 6px 0; }
    .meta { color: #666; margin-bottom: 24px; }
    h2 { margin-top: 22px; }
    ul { margin-top: 6px; }
    table { border-collapse: collapse; width: 100%; margin: 12px 0; }
    th, td { border: 1px solid #ddd; padding: 8px; vertical-align: top; }
    th { background: #f5f5f5; }
    .footer { margin-top: 28px; color: #888; font-size: 12px; }
  </style>
</head>
<body>
  <h1>${htmlEscape(title)}</h1>
<div class="meta">Date: ${htmlEscape(now)} • Scope: EASA compliance</div>
  ${htmlBody}
  <div class="footer">Genererad automatiskt.</div>
</body>
</html>`;

    // 4) HTML → PDF via PDFShift
    const pdfBytes = await htmlToPdfViaPDFShift(PDFSHIFT_API_KEY, fullHtml);

    // 5) Spara PDF i Supabase Storage (reports bucket)
    const reportId = crypto.randomUUID();
    const path = `${reportId}.pdf`;

    const uploadRes = await supabaseAdmin.storage
      .from("reports")
      .upload(path, pdfBytes, {
        contentType: "application/pdf",
        upsert: true,
      });

    if (uploadRes.error) {
      throw new Error(`Supabase upload error: ${uploadRes.error.message}`);
    }

    // 6) Skapa signed URL (7 dagar)
    const signed = await supabaseAdmin.storage
      .from("reports")
      .createSignedUrl(path, 60 * 60 * 24 * 7);

    if (signed.error) {
      throw new Error(`Supabase signed url error: ${signed.error.message}`);
    }

    return jsonResponse({
      reportId,
      reportUrl: signed.data.signedUrl,
      shortSummary,
    });
  } catch (e) {
    return jsonResponse(
      {
        error: (e as Error)?.message ?? "Unknown error",
        hint:
          "Om PDF:en är en skannad bild-PDF kan text inte extraheras utan OCR.",
      },
      500,
    );
  }
});
