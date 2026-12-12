// wakeFetch — fetch שמחכה לשרת שמתעורר משינה.
//
// בתכנית החינמית של Render השרת נרדם אחרי 15 דקות בלי פניות, וההתעוררות
// לוקחת בערך דקה (לפי התיעוד של Render). בזמן הזה הבקשה הראשונה מהמיני־אפ
// עלולה להיכשל ברשת או לקבל 502/503/504 מהשער של Render, או דף טעינה (HTML)
// במקום JSON. בלי ניסיון חוזר המסך מציג שגיאה, ורק רענון ידני עוזר.
//
// מה נשלח שוב, ולמה זה בטוח:
//   • 502/503/504 שלא בפורמט JSON — השער של Render ענה, והאפליקציה לא טיפלה
//     בבקשה. בטוח לכל method. 502/503 שהאפליקציה עצמה מחזירה (Airtable לא
//     זמין, "busy") הם תמיד JSON, ולכן חוזרים כמו שהם ולא נשלחים שוב.
//   • שגיאת רשת (fetch זרק) — רק GET/HEAD. בבקשה שכותבת אי אפשר לדעת אם
//     השרת כבר ביצע אותה לפני שהחיבור נפל, ולכן לא שולחים אותה פעמיים.
//   • HTML על נתיב /api/ בתשובה מוצלחת — רק GET/HEAD (דף הטעינה של Render).
// כל תשובה אחרת (כולל 4xx ו־500) חוזרת כמו שהיא, בלי שינוי בהתנהגות.

export const WAKE_DELAYS_MS: readonly number[] = [1000, 2000, 4000, 8000, 15000, 15000, 15000, 15000, 15000];

const GATEWAY_STATUSES = new Set([502, 503, 504]);

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface WakeFetchDeps {
  fetchImpl?: FetchLike;
  sleep?: (ms: number) => Promise<void>;
  delays?: readonly number[];
}

function isReadMethod(init?: RequestInit): boolean {
  const method = (init?.method ?? "GET").toUpperCase();
  return method === "GET" || method === "HEAD";
}

function isJson(r: Response): boolean {
  return (r.headers.get("content-type") ?? "").toLowerCase().includes("json");
}

function isGatewayWake(r: Response): boolean {
  return GATEWAY_STATUSES.has(r.status) && !isJson(r);
}

function looksLikeLoadingPage(url: string, r: Response): boolean {
  if (!r.ok || !url.includes("/api/")) return false;
  const type = r.headers.get("content-type") ?? "";
  return type.toLowerCase().startsWith("text/html");
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

export function makeWakeFetch(deps: WakeFetchDeps = {}): FetchLike {
  const delays = deps.delays ?? WAKE_DELAYS_MS;
  const sleep = deps.sleep ?? defaultSleep;
  return async function wakeFetch(input: string, init?: RequestInit): Promise<Response> {
    const doFetch: FetchLike = deps.fetchImpl ?? ((i, o) => fetch(i, o));
    const read = isReadMethod(init);
    for (let attempt = 0; ; attempt += 1) {
      const last = attempt >= delays.length;
      let r: Response;
      try {
        r = await doFetch(input, init);
      } catch (error) {
        if (!read || last) throw error;
        await sleep(delays[attempt]);
        continue;
      }
      const retry = isGatewayWake(r) || (read && looksLikeLoadingPage(input, r));
      if (!retry || last) return r;
      await sleep(delays[attempt]);
    }
  };
}

export const wakeFetch = makeWakeFetch();
