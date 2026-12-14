import { createClient } from "https://esm.sh/@supabase/supabase-js@2";

type TelegramUser = {
  id: number;
  first_name?: string;
  last_name?: string;
  username?: string;
  photo_url?: string;
};

const supabase = createClient(
  Deno.env.get("SUPABASE_URL")!,
  Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  { auth: { persistSession: false, autoRefreshToken: false } },
);
const botToken = Deno.env.get("TELEGRAM_BOT_TOKEN")!;
const ownerTelegramId = Deno.env.get("ADMIN_TELEGRAM_ID") || "8969194995";
const ownerAppId = Deno.env.get("ADMIN_APP_ID") || "8969194995";
const encoder = new TextEncoder();
const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "apikey, authorization, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

function respond(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

function hex(bytes: ArrayBuffer) {
  return Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function hmac(keyBytes: Uint8Array, value: string) {
  const key = await crypto.subtle.importKey(
    "raw",
    keyBytes,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  return crypto.subtle.sign("HMAC", key, encoder.encode(value));
}

async function verifyInitData(initData: string): Promise<TelegramUser | null> {
  if (!botToken || !initData) return null;
  const params = new URLSearchParams(initData);
  const receivedHash = params.get("hash") || "";
  const authDate = Number(params.get("auth_date"));
  if (!/^[a-f0-9]{64}$/i.test(receivedHash) || !Number.isInteger(authDate)) return null;
  if (authDate > Date.now() / 1000 + 60 || Date.now() / 1000 - authDate > 86400) return null;

  const checkString = Array.from(params.entries())
    .filter(([key]) => key !== "hash")
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${key}=${value}`)
    .join("\n");
  const secret = await hmac(encoder.encode("WebAppData"), botToken);
  const expectedHash = hex(await hmac(new Uint8Array(secret), checkString));
  if (expectedHash.length !== receivedHash.length) return null;
  let diff = 0;
  for (let i = 0; i < expectedHash.length; i++) {
    diff |= expectedHash.charCodeAt(i) ^ receivedHash.toLowerCase().charCodeAt(i);
  }
  if (diff !== 0) return null;

  try {
    const user = JSON.parse(params.get("user") || "null") as TelegramUser | null;
    return user && Number.isSafeInteger(user.id) && user.id > 0 ? user : null;
  } catch {
    return null;
  }
}

function randomAppId() {
  const random = new Uint32Array(1);
  crypto.getRandomValues(random);
  return String(10_000_000 + (random[0] % 90_000_000));
}

async function getWallet(user: TelegramUser) {
  const telegramId = String(user.id);
  const displayName = [user.first_name, user.last_name].filter(Boolean).join(" ") ||
    "Telegram foydalanuvchisi";
  const profile = {
    display_name: displayName,
    username: user.username || null,
    photo_url: user.photo_url || null,
    updated_at: new Date().toISOString(),
  };
  const { data: existing, error: readError } = await supabase
    .from("smo_wallets")
    .select("telegram_id,app_id,balance,display_name,username,photo_url")
    .eq("telegram_id", telegramId)
    .maybeSingle();
  if (readError) throw readError;
  if (existing) {
    const { data, error } = await supabase
      .from("smo_wallets")
      .update(profile)
      .eq("telegram_id", telegramId)
      .select("telegram_id,app_id,balance,display_name,username,photo_url")
      .single();
    if (error) throw error;
    return data;
  }

  let appId = telegramId === ownerTelegramId
    ? ownerAppId
    : String(10_000_000 + (Number(BigInt(telegramId) % 90_000_000n)));
  for (let attempt = 0; attempt < 20; attempt++) {
    const { data, error } = await supabase
      .from("smo_wallets")
      .insert({ telegram_id: telegramId, app_id: appId, ...profile })
      .select("telegram_id,app_id,balance,display_name,username,photo_url")
      .single();
    if (!error) return data;

    const { data: raced, error: raceError } = await supabase
      .from("smo_wallets")
      .select("telegram_id,app_id,balance,display_name,username,photo_url")
      .eq("telegram_id", telegramId)
      .maybeSingle();
    if (raceError) throw raceError;
    if (raced) return raced;
    if (error.code !== "23505") throw error;
    appId = randomAppId();
  }
  throw new Error("ID ajratib bo‘lmadi");
}

async function dailyEnergy(telegramId: string) {
  const day = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Tashkent",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
  const { data, error } = await supabase
    .from("smo_daily_taps")
    .select("tap_count")
    .eq("telegram_id", telegramId)
    .eq("tap_day", day)
    .maybeSingle();
  if (error) throw error;
  return 200 - (data?.tap_count || 0);
}

Deno.serve(async (request) => {
  if (request.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });
  if (request.method !== "POST") return respond({ ok: false, error: "POST talab qilinadi" }, 405);

  try {
    const body = await request.json();
    const user = await verifyInitData(String(body.initData || ""));
    if (!user) return respond({ ok: false, error: "Telegram tasdiqlanmadi. Ilovani Telegram ichidan oching." }, 401);

    const wallet = await getWallet(user);
    if (body.action === "wallet") {
      return respond({
        ok: true,
        appId: wallet.app_id,
        balance: Number(wallet.balance),
        energy: await dailyEnergy(String(user.id)),
      });
    }

    if (body.action === "lookup") {
      const id = String(body.id || "");
      if (!/^\d{8,10}$/.test(id)) return respond({ ok: false, error: "ID noto‘g‘ri" }, 400);
      const { data, error } = await supabase
        .from("smo_wallets")
        .select("app_id,display_name,username,photo_url")
        .eq("app_id", id)
        .maybeSingle();
      if (error) throw error;
      if (!data) return respond({ ok: false, error: "Bu ID mavjud emas" });
      return respond({
        ok: true,
        id: data.app_id,
        name: data.display_name,
        username: data.username,
        photo: data.photo_url,
      });
    }

    if (body.action === "tap") {
      const count = Number(body.count);
      if (!Number.isInteger(count) || count < 1 || count > 200) {
        return respond({ ok: false, error: "Bosishlar soni noto‘g‘ri" }, 400);
      }
      const { data, error } = await supabase.rpc("smo_record_taps", {
        p_telegram_id: user.id,
        p_count: count,
      });
      if (error) throw error;
      return respond(data);
    }

    if (body.action === "send") {
      const amount = Number(body.amt);
      const to = String(body.to || "");
      const transferId = String(body.transferId || "");
      if (!/^\d{8,10}$/.test(to) || !Number.isSafeInteger(amount) || amount < 100 || amount > 999999999) {
        return respond({ ok: false, error: "ID yoki miqdor noto‘g‘ri" }, 400);
      }
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(transferId)) {
        return respond({ ok: false, error: "Transfer identifikatori noto‘g‘ri" }, 400);
      }
      const { data, error } = await supabase.rpc("smo_transfer_coins", {
        p_from_telegram_id: user.id,
        p_to_app_id: to,
        p_amount: amount,
        p_transfer_id: transferId,
      });
      if (error) throw error;
      return respond(data);
    }

    return respond({ ok: false, error: "Amal qo‘llab-quvvatlanmaydi" }, 400);
  } catch (error) {
    console.error("wallet-transfer failed", error);
    return respond({ ok: false, error: "Server xatosi. Sozlamalarni tekshiring." }, 500);
  }
});
