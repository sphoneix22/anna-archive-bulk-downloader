// Copyright (C) 2026 sphoneix22
// SPDX-License-Identifier: GPL-3.0-only
// Educational and illustrative use only; see the Disclaimer in README.md.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const batchMode = process.argv[2] === '--batch';
// argv: url outPath [profileDir] [mode] [waitSeconds]
// batch: --batch requests.json results.json [profileDir] [concurrency] [waitSeconds]
// mode is "download" (default) or "page" (return the rendered HTML).
const url = process.argv[2];
const outPath = process.argv[3];
const mode = process.argv[5] || 'download';
const waitSeconds = parseInt(process.argv[6], 10) || 60;
const home = os.homedir();
function defaultProfileDir() {
  if (process.platform === 'darwin') {
    return path.join(home, 'Library', 'Caches', 'anna-archive', 'cloak-profile');
  }
  if (process.platform === 'win32') {
    return path.join(process.env.LOCALAPPDATA || path.join(home, 'AppData', 'Local'),
      'anna-archive', 'cloak-profile');
  }
  return path.join(process.env.XDG_CACHE_HOME || path.join(home, '.cache'),
    'anna-archive', 'cloak-profile');
}
const profileDir = process.argv[4] || defaultProfileDir();
const moduleCandidates = [
  process.env.CLOAKBROWSER_MODULE,
  'cloakbrowser',
  path.join(process.cwd(), 'node_modules', 'cloakbrowser', 'dist', 'index.js'),
  path.join(home, '.npm-global', 'lib', 'node_modules', 'cloakbrowser', 'dist', 'index.js'),
].filter(Boolean);
const progressPath = path.join(path.dirname(outPath), 'cloak-progress.log');
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

function progress(msg) {
  const line = `    anna: ${msg}\n`;
  try { fs.appendFileSync(progressPath, line); } catch {}
  try { process.stderr.write(line); } catch {}
}
const result = {
  ok: false, url, finalUrl: null, title: null, countdown: null, link: null,
  redirected: false, blocked: false, challenge: false, note: null, error: null,
  snippet: '', text: '',
};

function acceptLink(raw) {
  let href = raw.replace(/&amp;/g, '&').trim();
  href = href.replace(/[).,;]+$/, '');
  if (!/^https?:\/\//i.test(href)) return null;
  if (/annas-archive|z-lib/i.test(href)) return null;
  if (/\/anon\/|\/dl\/|\.(epub|pdf|mobi|azw3?|djvu|fb2|cbz|cbr|txt|rtf|docx?)(\?|$)/i.test(href)) return href;
  return null;
}

function parse(html) {
  const countdown =
    (html.match(/js-partner-countdown[^>]*>\s*(\d+)/i) || [])[1] ||
    (html.match(/(?:please wait|attendi|veuillez patienter|bitte warten|espere|aguarde)[\s\S]{0,200}?(\d+)/i) || [])[1] ||
    null;

  let link = null;
  // 1) href / value / data-* attributes (regular links and "copy URL" fields).
  for (const m of html.matchAll(/(?:href|value|data-[a-z0-9_-]+)="([^"]+)"/gi)) {
    link = acceptLink(m[1]);
    if (link) break;
  }
  // 2) URLs written as visible text (some Slow Partner Servers).
  if (!link) {
    const text = html
      .replace(/<script\b[\s\S]*?<\/script>|<style\b[\s\S]*?<\/style>/gi, ' ')
      .replace(/<[^>]+>/g, ' ')
      .replace(/&amp;/g, '&');
    for (const m of text.matchAll(/https?:\/\/[^\s"'<>]+/gi)) {
      link = acceptLink(m[0]);
      if (link) break;
    }
  }
  return { countdown: countdown ? parseInt(countdown, 10) : null, link };
}

async function info(page) {
  try {
    return { title: await page.title(), html: await page.content() };
  } catch {
    return null;
  }
}

async function waitChallenge(page, maxMs = 60000, pageMode = false) {
  const end = Date.now() + maxMs;
  let last = null;
  let phase = '';
  const contentPattern = pageMode
    ? /js-vim-focus|Results?\s+\d+\s*-\s*\d+|No results|No files found|\/md5\//i
    : /Slow Partner|js-partner-countdown|Download with short filename|\/anon\/|File not found|not available|Daily limit|50[234]\s+(Bad Gateway|Service Temporarily Unavailable|Gateway Time-out)|To download, copy this URL/i;
  while (Date.now() < end) {
    await sleep(1500);
    const i = await info(page);
    if (!i) continue;
    last = i;
    i.redirected = !pageMode && /\/md5\//.test(page.url());
    if (/could not verify|manual check|ddg-captcha/i.test(i.html)) {
      progress('DDoS-Guard: manual captcha');
      return i;
    }
    if (/Please wait a few seconds/i.test(i.html)) {
      if (phase !== 'js') progress('DDoS-Guard: waiting for the JS check');
      phase = 'js';
      continue;
    }
    if (/DDoS-Guard/i.test(i.title) && !contentPattern.test(i.html)) continue;
    if (contentPattern.test(i.html)) {
      if (pageMode) {
        if (phase !== 'ready') progress('page loaded');
        return i;
      }
      if (/50[234]\s+(Bad Gateway|Service Temporarily Unavailable|Gateway Time-out)/i.test(i.html)) {
        progress('partner: 502/503/504');
      } else if (phase !== 'ready') {
        progress('partner page loaded');
      }
      return i;
    }
    if (pageMode) {
      // Any non-challenge page with a body is ready (e.g. a search with no hits).
      if (!/DDoS-Guard|Checking your browser/i.test(i.title) && i.html.trim().length > 500) {
        if (phase !== 'ready') progress('page loaded');
        return i;
      }
      continue;
    }
    // slow_download redirected to the book page: there is no partner.
    if (i.redirected) {
      const ready = await page.evaluate(() => document.readyState).catch(() => null);
      if (ready === 'complete') {
        progress('slow_download redirected to the book page: no partner');
        return i;
      }
    }
    // Title already changed but body still empty: keep waiting.
  }
  return last || await info(page);
}

async function gotoPage(page, target) {
  let lastError;
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      await page.goto(target, { waitUntil: 'domcontentloaded', timeout: 30000 });
      return;
    } catch (e) {
      lastError = e;
      await sleep(2000);
    }
  }
  throw lastError;
}

function visibleText(html) {
  return html
    .replace(/<script\b[\s\S]*?<\/script>|<style\b[\s\S]*?<\/style>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

async function loadCloakBrowser() {
  const errors = [];
  for (const candidate of moduleCandidates) {
    try {
      return await import(candidate);
    } catch (error) {
      errors.push(`${candidate}: ${error.message}`);
    }
  }
  throw new Error(`cannot load the cloakbrowser module (${errors.join('; ')})`);
}

// ---------------------------------------------------------------------------
// Batch mode: open several Slow Partner pages in one browser so their
// countdowns run at the same time instead of one after another.
// ---------------------------------------------------------------------------

async function resolveBatchPage(page, request, waitSeconds) {
  const out = {
    id: request.id, link: null, note: null, countdown: null,
    redirected: false, blocked: false, challenge: false, snippet: '',
  };
  const tag = request.id.slice(0, 8);

  await gotoPage(page, request.url);
  let i = await waitChallenge(page, waitSeconds * 1000);
  if (!i) throw new Error('page not readable after the challenge');
  let p = parse(i.html);

  // Partner server 502/503/504: reload the same URL a couple of times.
  for (let attempt = 0; !p.link && attempt < 2; attempt++) {
    if (!/50[234]\s+(Bad Gateway|Service Temporarily Unavailable|Gateway Time-out)/i.test(i.html)) break;
    progress(`[${tag}] partner 5xx: retrying`);
    await sleep(8000);
    await gotoPage(page, request.url);
    i = await waitChallenge(page, waitSeconds * 1000);
    if (!i) throw new Error('page not readable after the 5xx retry');
    p = parse(i.html);
  }

  let rounds = 0;
  while (p.countdown && !p.link && rounds < 3) {
    out.countdown = p.countdown;
    progress(`[${tag}] countdown ${p.countdown}s: waiting ${p.countdown + 3}s`);
    await sleep((p.countdown + 3) * 1000);
    // Other pages keep counting down while this one sleeps: the waits overlap.
    i = await info(page);
    if (i) {
      p = parse(i.html);
      if (p.link) break;
    }
    await gotoPage(page, request.url);
    i = await waitChallenge(page, waitSeconds * 1000);
    if (!i) throw new Error('page not readable after the reload');
    p = parse(i.html);
    rounds++;
  }

  out.link = p.link;
  out.countdown = p.countdown ?? out.countdown;
  out.redirected = Boolean(i.redirected);
  out.blocked = /could not verify|manual check|ddg-captcha/i.test(i.html);
  out.challenge = /Please wait a few seconds/i.test(i.html);
  const text = visibleText(i.html);
  const pos = text.search(/Slow Partner|Download with short filename|File not found|not available|Daily limit|Bad Gateway/i);
  out.snippet = out.redirected && !out.link
    ? `no Slow Partner download available${i.title ? ` - ${i.title}` : ''}`
    : (pos >= 0
      ? text.slice(Math.max(0, pos - 120), pos + 320)
      : text.slice(0, 400));
  if (!out.link) {
    if (out.redirected) out.note = 'no Slow Partner download available';
    else if (out.blocked) out.note = 'DDoS-Guard manual captcha';
    else if (out.challenge) out.note = 'DDoS-Guard challenge not completed';
    else if (/502 Bad Gateway/i.test(text)) out.note = '502 Bad Gateway from partner';
    else if (/503 Service Temporarily Unavailable/i.test(text)) out.note = '503 from partner';
    else if (/504 Gateway Time-out/i.test(text)) out.note = '504 from partner';
    else if (/File not found/i.test(text)) out.note = 'File not found';
    else if (/not available/i.test(text)) out.note = 'not available';
    else if (/daily limit/i.test(text)) out.note = 'Daily limit';
    else out.note = 'no link on the page';
  }
  return out;
}

async function runBatch() {
  const requestsPath = process.argv[3];
  const resultsPath = process.argv[4];
  const profile = process.argv[5] || defaultProfileDir();
  const concurrency = Math.max(1, parseInt(process.argv[6], 10) || 3);
  const waitSeconds = Math.max(1, parseInt(process.argv[7], 10) || 60);
  const state = { results: [], blocked: false, limit: false, error: null };
  const save = () => {
    try { fs.writeFileSync(resultsPath, JSON.stringify(state)); } catch {}
  };

  let requests = [];
  try {
    requests = JSON.parse(fs.readFileSync(requestsPath, 'utf8'));
  } catch (error) {
    state.error = `cannot read requests: ${error.message}`;
    save();
    return;
  }

  let ctx;
  try {
    progress(`batch: ${requests.length} pages, ${concurrency} at a time`);
    const { launchPersistentContext } = await loadCloakBrowser();
    ctx = await launchPersistentContext({ userDataDir: profile, headless: true });

    const queue = [...requests];
    const results = new Map();
    let stop = false;

    const worker = async () => {
      while (!stop) {
        const request = queue.shift();
        if (!request) return;
        let out;
        try {
          const page = await ctx.newPage();
          try {
            out = await resolveBatchPage(page, request, waitSeconds);
          } finally {
            await page.close().catch(() => {});
          }
        } catch (error) {
          out = {
            id: request.id, link: null,
            note: `error: ${error && error.message ? error.message : error}`,
            countdown: null, redirected: false, blocked: false,
            challenge: false, snippet: '',
          };
        }
        results.set(request.id, out);
        state.results = requests.map(item => results.get(item.id)).filter(Boolean);
        save();
        if (out.blocked) { state.blocked = true; stop = true; }
        if (/daily limit/i.test(out.note || '')) { state.limit = true; stop = true; }
        progress(`[${request.id.slice(0, 8)}] ${out.link ? 'link found' : `no link (${out.note})`}`);
      }
    };

    const workers = [];
    for (let i = 0; i < Math.min(concurrency, requests.length); i++) workers.push(worker());
    await Promise.all(workers);
    progress(`batch done: ${results.size}/${requests.length} pages`);
  } catch (error) {
    state.error = String(error && error.message ? error.message : error);
    progress(`batch error: ${state.error}`);
  } finally {
    if (ctx) await ctx.close().catch(() => {});
    save();
  }
}

if (batchMode) {
  await runBatch();
  process.exit(process.exitCode || 0);
}

let ctx;
try {
  progress(`starting ${url}`);
  const { launchPersistentContext } = await loadCloakBrowser();
  ctx = await launchPersistentContext({ userDataDir: profileDir, headless: true });
  const page = ctx.pages()[0] || await ctx.newPage();
  await gotoPage(page, url);
  let i = await waitChallenge(page, waitSeconds * 1000, mode === 'page');
  if (!i) throw new Error('page not readable after the challenge');

  if (mode === 'page') {
    result.finalUrl = page.url();
    result.title = i.title;
    result.html = i.html;
    result.blocked = /could not verify|manual check|ddg-captcha/i.test(i.html);
    result.challenge = /Please wait a few seconds/i.test(i.html) ||
      /DDoS-Guard/i.test(i.title);
    result.ok = !result.blocked && !result.challenge && i.html.trim().length > 0;
    if (!result.ok) {
      if (result.blocked) result.note = 'DDoS-Guard manual captcha';
      else if (result.challenge) result.note = 'DDoS-Guard challenge not completed';
      else result.note = 'empty page';
    }
    progress(result.ok ? 'page ready' : `page not ready (${result.note})`);
  } else {
    progress('page loaded');
    let p = parse(i.html);

    // Partner server 502/503/504: reload the same URL a couple of times.
    for (let attempt = 0; !p.link && attempt < 2; attempt++) {
      if (!/50[234]\s+(Bad Gateway|Service Temporarily Unavailable|Gateway Time-out)/i.test(i.html)) break;
      progress('partner 5xx: retrying');
      await sleep(8000);
      await gotoPage(page, url);
      i = await waitChallenge(page);
      if (!i) throw new Error('page not readable after the 5xx retry');
      p = parse(i.html);
    }

    let rounds = 0;
    while (p.countdown && !p.link && rounds < 3) {
      result.countdown = p.countdown;
      progress(`countdown ${p.countdown}s: waiting ${p.countdown + 3}s`);
      await sleep((p.countdown + 3) * 1000);
      // The page may have refreshed on its own during the countdown.
      i = await info(page);
      if (i) {
        p = parse(i.html);
        if (p.link) break;
      }
      await gotoPage(page, url);
      i = await waitChallenge(page);
      if (!i) throw new Error('page not readable after the reload');
      p = parse(i.html);
      rounds++;
    }

    result.finalUrl = page.url();
    result.title = i.title;
    result.link = p.link;
    result.countdown = p.countdown ?? result.countdown;
    result.redirected = Boolean(i.redirected);
    result.blocked = /could not verify|manual check|ddg-captcha/i.test(i.html);
    result.challenge = /Please wait a few seconds/i.test(i.html);
    const text = visibleText(i.html);
    result.text = text.slice(0, 1200);
    const zlibOnly = /Z-Library/i.test(text) && !/Slow Partner/i.test(text);
    if (!result.link && result.redirected) {
      result.note = zlibOnly
        ? 'no Slow Partner download available (only Z-Library)'
        : 'no Slow Partner download available';
    }
    const pos = text.search(/Slow Partner|Download with short filename|File not found|not available|Daily limit|Bad Gateway/i);
    result.snippet = result.redirected && !result.link
      ? `${result.note}${i.title ? ` - ${i.title}` : ''}`
      : (pos >= 0
        ? text.slice(Math.max(0, pos - 120), pos + 320)
        : text.slice(0, 400));
    if (!result.link) {
      if (result.redirected) {
        // Explicit note already set above.
      } else if (result.blocked) result.note = 'DDoS-Guard manual captcha';
      else if (result.challenge) result.note = 'DDoS-Guard challenge not completed';
      else if (/502 Bad Gateway/i.test(text)) result.note = '502 Bad Gateway from partner';
      else if (/503 Service Temporarily Unavailable/i.test(text)) result.note = '503 from partner';
      else if (/504 Gateway Time-out/i.test(text)) result.note = '504 from partner';
      else if (/File not found/i.test(text)) result.note = 'File not found';
      else if (/not available/i.test(text)) result.note = 'not available';
      else if (/daily limit/i.test(text)) result.note = 'Daily limit';
      else result.note = 'no link on the page';
    }
    result.ok = Boolean(result.link);
    progress(result.link ? 'link found' : `no link (${result.note})`);
  }
} catch (e) {
  result.error = String(e && e.message ? e.message : e);
  progress(`error: ${result.error}`);
} finally {
  if (ctx) await ctx.close().catch(() => {});
}
fs.writeFileSync(outPath, JSON.stringify(result));
console.log(JSON.stringify(result));
process.exitCode = result.error ? 1 : 0;
