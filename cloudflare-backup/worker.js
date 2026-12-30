/**
 * Cloudflare Workers entrypoint for Holding Radar's independent Cron backup.
 *
 * Uses a SQLite-backed Durable Object (`DispatchCoordinator`) to guarantee atomic,
 * serialized single-dispatch locking across isolates on Cloudflare's Free Plan.
 */

import { DurableObject } from "cloudflare:workers";
import { DispatchCoordinatorCore, runBackupCheck } from "./core.js";

export class DispatchCoordinator extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.core = new DispatchCoordinatorCore(ctx.storage.sql);
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "POST" && url.pathname === "/claim") {
      const payload = await request.json();
      const result = this.core.claim(payload);
      return Response.json(result);
    }
    if (request.method === "POST" && url.pathname === "/finalize") {
      const payload = await request.json();
      const result = this.core.finalize(payload);
      return Response.json(result);
    }
    return new Response("Not Found", { status: 404 });
  }
}

export default {
  async scheduled(controller, env, ctx) {
    const now = controller && controller.scheduledTime ? new Date(controller.scheduledTime) : new Date();
    ctx.waitUntil(runBackupCheck(env, { now }));
  },

  async fetch() {
    return Response.json({
      service: "holding-radar-cron-backup",
      status: "ok",
      schedule: "30 11 * * * (19:30 Asia/Taipei daily, gated by verified TWSE calendar)",
    });
  },
};
