#!/usr/bin/env node
/**
 * pr_social_follows.js [count]
 *
 * Follow Instagram lewat pr.social — alur (sesuai prosedur manual):
 *   1. buka https://pr.social/tasks?net=instagram
 *   2. pilih yang "follow on Instagram"
 *   3. klik tombol Start
 *   4. klik tombol panah di bawah "Open profile and follow it"
 *      (fallback: buka langsung alamat profil Instagram dari kolomnya)
 *   5. di tab baru profil Instagram -> klik Follow
 *   6. kembali ke tab pr.social -> klik "Check my follow" -> klik "Next task"
 *   Ulangi sebanyak [count] (default 1, maks 100).
 *
 * Kasus khusus: jika muncul "you have another task in progress":
 *   klik "open the task" -> lakukan langkah 4-5 (panah / URL profil, pastikan
 *   Follow) -> kembali ke tab pr.social -> klik "Check my follow".
 *   (tanpa Start / Next task — task lama dilanjutkan)
 *
 * Koneksi ke browser automation lewat CDP (default http://127.0.0.1:9228,
 * override: env CDP_ENDPOINT). Laporan Telegram dikirim HANYA jika follow > 0:
 *   "pekerjaan saya Oyen selesai, tugas pr.social follow <N> akun
 *    (<N> merupakan jumlah yg di follow)"
 *
 * Dipanggil timer systemd:
 *   node pr_social_follows.js 20   (pagi 01:00)
 *   node pr_social_follows.js 15   (siang 12:00 / malam 22:00)
 */

"use strict";

const CDP_ENDPOINT = process.env.CDP_ENDPOINT || "http://127.0.0.1:9228";
const TASKS_URL = "https://pr.social/tasks?net=instagram";
const TELEGRAM_CONFIG = process.env.TELEGRAM_CONFIG || "/home/vo/virtual-office-data/refika-telegram.json";
const STEP_TIMEOUT = 20000;

let playwright;
try {
  playwright = require("playwright");
} catch (e) {
  playwright = require("/home/vo/vo-ollama-check/agent-browser-mcp/node_modules/playwright");
}

const log = (...a) => console.log(new Date().toISOString(), "-", ...a);

function parseCount() {
  const n = parseInt(process.argv[2] || "1", 10);
  if (Number.isNaN(n) || n < 1) return 1;
  return Math.min(n, 100);
}

async function clickFirst(page, locator, label) {
  const el = locator.first();
  await el.waitFor({ state: "visible", timeout: STEP_TIMEOUT });
  await el.click();
  log("klik:", label);
  await page.waitForTimeout(1200);
}

/** Cari URL profil Instagram pada baris task yang sedang aktif. */
async function findProfileUrl(page) {
  try {
    const row = page.locator("text=Open profile and follow it").first();
    const scope = row.locator("xpath=ancestor::tr[1]").first();
    const link = scope.locator('a[href*="instagram.com/"]').first();
    if ((await link.count()) > 0) {
      return await link.getAttribute("href");
    }
  } catch (e) { /* lanjut ke fallback */ }
  // fallback: anchor instagram.com pertama di halaman
  try {
    const any = page.locator('a[href*="instagram.com/"]').first();
    if ((await any.count()) > 0) return await any.getAttribute("href");
  } catch (e) { /* abaikan */ }
  return null;
}

/** Klik tombol panah di bawah "Open profile and follow it", atau buka URL profil. */
async function openProfile(page, context) {
  try {
    const arrow = page
      .locator("text=Open profile and follow it")
      .first()
      .locator("xpath=self::*//*[self::button or self::a][.//self::*[contains(@class,'arrow') or contains(@class,'chevron') or contains(@class,'caret')]]")
      .first();
    if ((await arrow.count()) > 0) {
      const [popup] = await Promise.all([
        context.waitForEvent("page", { timeout: STEP_TIMEOUT }),
        arrow.click(),
      ]);
      await popup.waitForLoadState("domcontentloaded").catch(() => {});
      log("profil terbuka via tombol panah:", popup.url());
      return popup;
    }
  } catch (e) {
    log("tombol panah tidak ditemukan, coba URL dari kolom...");
  }
  const href = await findProfileUrl(page);
  if (!href) throw new Error("alamat profil Instagram tidak ditemukan di halaman task");
  const popup = await context.newPage();
  await popup.goto(href, { waitUntil: "domcontentloaded", timeout: STEP_TIMEOUT });
  log("profil terbuka via URL kolom:", href);
  return popup;
}

/** Klik Follow di halaman profil Instagram. Return true jika tombol berhasil diklik. */
async function clickFollow(profilePage) {
  await profilePage.waitForTimeout(2500); // tunggu render tombol
  for (const re of [/^follow$/i, /^ikuti$/i, /^follow back$/i]) {
    const btn = profilePage.getByRole("button", { name: re }).first();
    try {
      if ((await btn.count()) > 0 && await btn.isVisible()) {
        await btn.click();
        log("klik Follow di profil Instagram");
        await profilePage.waitForTimeout(1500);
        return true;
      }
    } catch (e) { /* coba regex berikutnya */ }
  }
  log("tombol Follow tidak ditemukan (mungkin sudah di-follow)");
  return false;
}

/** Deteksi "you have another task in progress" -> klik "open the task".
 *  Return true bila banner ditemukan dan tombolnya berhasil diklik. */
async function resolveInProgress(page) {
  try {
    const msg = page.getByText(/you have another task in progress/i).first();
    if ((await msg.count()) === 0 || !(await msg.isVisible())) return false;
    log('muncul "you have another task in progress"');
    const btn = page.getByRole("button", { name: /open the task/i }).first();
    const any = page.getByText(/open the task/i).first();
    const target = (await btn.count()) > 0 ? btn : any;
    await target.waitFor({ state: "visible", timeout: STEP_TIMEOUT });
    await target.click();
    log('klik: "open the task"');
    await page.waitForTimeout(1500);
    return true;
  } catch (e) {
    log('gagal klik "open the task":', e.message);
    return false;
  }
}

/** Satu siklus task: start -> profil -> follow -> check -> next.
 *  Bila ada task lama yang belum selesai ("another task in progress"),
 *  task lama dilanjutkan tanpa Start/Next task. */
async function doOneTask(page, context, index) {
  log(`--- task #${index} ---`);
  let resumed = await resolveInProgress(page);
  if (!resumed) {
    // pilih yang "follow on Instagram"
    try {
      await clickFirst(page, page.getByText(/follow on instagram/i), 'pilihan "follow on Instagram"');
    } catch (e) {
      log('pilihan "follow on Instagram" tidak terlihat, lanjut...');
    }
    // Start
    await clickFirst(page, page.getByRole("button", { name: /^start$/i }), "Start");
    // banner bisa muncul justru setelah Start
    resumed = await resolveInProgress(page);
  }
  // buka profil + follow (panah di bawah "Open profile and follow it" / URL kolom)
  const profile = await openProfile(page, context);
  let followed = false;
  try {
    followed = await clickFollow(profile);
  } finally {
    await profile.close().catch(() => {});
  }
  // kembali ke tab pr.social -> check my follow
  await clickFirst(page, page.getByText(/check my follow/i), "Check my follow");
  if (resumed) {
    // alur task lama selesai di "check my follow" — tanpa Next task
    log(`task #${index} (lanjutan) selesai`);
  } else {
    await clickFirst(page, page.getByText(/next task/i), "Next task");
  }
  return followed;
}

async function sendTelegram(text) {
  try {
    const fs = require("fs");
    const cfg = JSON.parse(fs.readFileSync(TELEGRAM_CONFIG, "utf8"));
    const url = `https://api.telegram.org/bot${cfg.bot_token}/sendMessage`;
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: cfg.chat_id, text }),
    });
    log("telegram:", res.ok ? "terkirim" : `gagal (${res.status})`);
  } catch (e) {
    log("telegram gagal:", e.message);
  }
}

(async () => {
  const count = parseCount();
  log(`pr_social_follows mulai | count=${count} | CDP=${CDP_ENDPOINT}`);
  const browser = await playwright.connectOverCDP(CDP_ENDPOINT);
  const context = browser.contexts()[0] || (await browser.newContext());
  const page = await context.newPage();
  let done = 0;

  try {
    await page.goto(TASKS_URL, { waitUntil: "domcontentloaded", timeout: 30000 });
    log("halaman tugas terbuka:", TASKS_URL);
    await page.waitForTimeout(2500);

    for (let i = 1; i <= count; i++) {
      try {
        const followed = await doOneTask(page, context, i);
        if (followed) done++;
      } catch (e) {
        log(`task #${i} gagal:`, e.message);
        await page.screenshot({ path: `/tmp/pr_social_fail_${Date.now()}.png` }).catch(() => {});
        // pulihkan ke halaman tugas lalu lanjut
        await page.goto(TASKS_URL, { waitUntil: "domcontentloaded", timeout: 30000 }).catch(() => {});
        await page.waitForTimeout(2500);
      }
    }
    log(`selesai | follow berhasil: ${done}/${count}`);
    if (done > 0) {
      await sendTelegram(
        `pekerjaan saya Oyen selesai, tugas pr.social follow ${done} akun (${done} merupakan jumlah yg di follow)`
      );
    }
  } finally {
    await page.close().catch(() => {});
    await browser.close().catch(() => {});
  }
  process.exit(0);
})().catch((e) => {
  log("FATAL:", e.message);
  process.exit(1);
});
