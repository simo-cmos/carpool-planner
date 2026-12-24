// Holds a copy of each hosted trip until its time limit, so a restart of the app does not lose it.
// The app sends the whole trip after every change. An alarm deletes it at the time the app gives.
import { DurableObject } from "cloudflare:workers";

const MAX_BYTES = 1_900_000; // a stored value may be 2 MB at most
const MAX_KEEP_MS = 7 * 24 * 3600 * 1000;

export class Trip extends DurableObject {
  async save(content, expiresAt) {
    await this.ctx.storage.put({ content, expiresAt });
    await this.ctx.storage.setAlarm(expiresAt);
  }

  async load() {
    const expiresAt = await this.ctx.storage.get("expiresAt");
    if (!expiresAt || expiresAt <= Date.now()) return null;
    return await this.ctx.storage.get("content");
  }

  async remove() {
    await this.ctx.storage.deleteAlarm();
    await this.ctx.storage.deleteAll();
  }

  async alarm() {
    await this.ctx.storage.deleteAll();
  }
}

async function isAuthorized(request, key) {
  if (!key) return false;
  const digest = (text) => crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  const [given, expected] = await Promise.all([
    digest(request.headers.get("Authorization") ?? ""),
    digest(`Bearer ${key}`),
  ]);
  return crypto.subtle.timingSafeEqual(given, expected);
}

export default {
  async fetch(request, env) {
    if (!(await isAuthorized(request, env.STORE_KEY))) return new Response("Unauthorized", { status: 401 });
    const match = new URL(request.url).pathname.match(/^\/trips\/([0-9a-f]{20})$/);
    if (!match) return new Response("Not found", { status: 404 });
    const trip = env.TRIPS.getByName(match[1]);

    if (request.method === "GET") {
      const content = await trip.load();
      return content ? new Response(content) : new Response("Not found", { status: 404 });
    }
    if (request.method === "DELETE") {
      await trip.remove();
      return new Response(null, { status: 204 });
    }
    if (request.method === "PUT") {
      const expiresAt = Number(request.headers.get("X-Expires-At"));
      const now = Date.now();
      if (!(expiresAt > now && expiresAt <= now + MAX_KEEP_MS)) return new Response("Bad expiry", { status: 400 });
      const content = await request.arrayBuffer();
      if (content.byteLength > MAX_BYTES) return new Response("Too large", { status: 413 });
      await trip.save(content, expiresAt);
      return new Response(null, { status: 204 });
    }
    return new Response("Method not allowed", { status: 405 });
  },
};
