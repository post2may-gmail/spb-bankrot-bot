/**
 * Бесплатный прокси Bot API для хостингов, где api.telegram.org недоступен
 * (типичный ConnectTimeout на Timeweb Apps).
 *
 * Деплой (один раз):
 *   1) Зарегистрируйтесь на https://dash.cloudflare.com → Workers
 *   2) Create Worker → вставьте этот файл → Deploy
 *   3) Скопируйте URL вида https://tg-proxy.ВАШ_АККАУНТ.workers.dev
 *   4) В Timeweb Apps добавьте переменную:
 *        TELEGRAM_API_BASE=https://tg-proxy.ВАШ_АККАУНТ.workers.dev
 *      (без слэша в конце) и сделайте Redeploy.
 *
 * Прокси только пересылает /bot<token>/... на api.telegram.org.
 */
export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "") {
      return new Response("spb-bankrot-bot telegram proxy ok\n", {
        status: 200,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
    if (!url.pathname.startsWith("/bot")) {
      return new Response("only /bot* paths are allowed\n", { status: 404 });
    }
    const target = new URL(request.url);
    target.hostname = "api.telegram.org";
    target.protocol = "https:";
    target.port = "";
    const init = {
      method: request.method,
      headers: request.headers,
      redirect: "follow",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = await request.arrayBuffer();
    }
    // Cloudflare Workers могут ходить на api.telegram.org.
    return fetch(target.toString(), init);
  },
};
