// Unico punto che possiede la chiave amministrativa dello Storage. Accetta solo il backend NEXUS,
// riconosciuto da una chiave casuale di cui il database conserva l'impronta.
import { createClient } from "npm:@supabase/supabase-js@2";
import postgres from "npm:postgres@3";

const BUCKET = "nexus-documents";
const sql = postgres(Deno.env.get("SUPABASE_DB_URL")!, { max: 1, prepare: false, idle_timeout: 20 });
const secret = JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}").default ?? Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
const storage = createClient(Deno.env.get("SUPABASE_URL")!, secret, { auth: { persistSession: false } }).storage.from(BUCKET);

function same(a: string, b: string) {
  let different = a.length ^ b.length;
  for (let i = 0; i < a.length; i++) different |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return different === 0;
}

Deno.serve(async (request) => {
  if (request.method !== "POST") return new Response(null, { status: 405 });
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(request.headers.get("x-nexus-key") ?? ""));
  const given = Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, "0")).join("");
  const [row] = await sql`select digest from public.life_storage_key where id = 1`;
  if (!row || !same(given, row.digest)) return new Response(null, { status: 401 });
  const { operation, path } = await request.json().catch(() => ({}));
  if (typeof path !== "string" || !/^[a-f0-9]{32}$/.test(path)) return new Response(null, { status: 400 });
  if (operation === "upload") {
    const { data, error } = await storage.createSignedUploadUrl(path);
    return error ? new Response(null, { status: 502 }) : Response.json({ url: data.signedUrl });
  }
  if (operation === "download") {
    const { data, error } = await storage.createSignedUrl(path, 600);
    return error ? new Response(null, { status: 502 }) : Response.json({ url: data.signedUrl });
  }
  if (operation === "remove") {
    const { error } = await storage.remove([path]);
    return error ? new Response(null, { status: 502 }) : Response.json({ removed: true });
  }
  return new Response(null, { status: 400 });
});
