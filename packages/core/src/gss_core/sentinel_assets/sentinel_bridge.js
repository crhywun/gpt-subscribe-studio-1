#!/usr/bin/env node
/**
 * sentinel_bridge.js —— 用真·sdk.js（Node/V8 运行）生成 create_account 需要的
 * openai-sentinel-token（真 t）+ openai-sentinel-so-token（真 so 设备指纹）。
 *
 * 纯 Python/httpx 拿不到 so-token（它由混淆 sdk.js 采集浏览器传感器算出），
 * 这里在 Node 里铺好浏览器 shim（sentinel_bootstrap.js）+ 加载真 sdk.js，
 * 调 SentinelSDK.__proto2(flow) 拿 {t, so, c, seed, diff, powReq}，
 * Node 侧解 PoW 拼装两个 header 值，JSON 打到 stdout。
 *
 * Input: {identity, metadata, transport, impersonate, deviceId, flow, proxy, version}.
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

// Resolve the Python used by the project before falling back to PATH. The
// proxy transport helper is launched from this Node process, and Windows
// installations commonly have only the project venv (no `python.exe` PATH
// entry).
function resolvePython() {
  const configured = String(process.env.PYTHON_BIN || process.env.SENTINEL_PYTHON || "").trim();
  if (configured) return configured;
  const projectRoot = path.resolve(__dirname, "..", "..");
  const local = process.platform === "win32"
    ? path.join(projectRoot, ".venv", "Scripts", "python.exe")
    : path.join(projectRoot, ".venv", "bin", "python");
  if (fs.existsSync(local)) return local;
  return process.platform === "win32" ? "python" : "python3";
}

function readStdin() {
  return new Promise((resolve) => {
    let buf = "";
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (d) => (buf += d));
    process.stdin.on("end", () => resolve(buf));
  });
}

// ---- PoW（对齐 sentinel.go：configArray(answer=true) + fnv1a32 + b64） ----
function fnv1a32(buf) {
  let h = 0x811c9dc5 >>> 0;
  for (let i = 0; i < buf.length; i++) {
    h ^= buf[i];
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  h ^= h >>> 16;
  h = Math.imul(h, 2246822507) >>> 0;
  h ^= h >>> 13;
  h = Math.imul(h, 3266489909) >>> 0;
  h ^= h >>> 16;
  return h >>> 0;
}

function b64Compact(v) {
  return Buffer.from(JSON.stringify(v), "utf8").toString("base64");
}

function uuidv4() {
  const b = require("crypto").randomBytes(16);
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = [...b].map((x) => (x + 0x100).toString(16).slice(1));
  return `${h[0]}${h[1]}${h[2]}${h[3]}-${h[4]}${h[5]}-${h[6]}${h[7]}-${h[8]}${h[9]}-${h[10]}${h[11]}${h[12]}${h[13]}${h[14]}${h[15]}`;
}

const SEP = "\u2212"; // U+2212 MINUS SIGN
const ANS_SDK_URL = "https://sentinel.openai.com/backend-api/sentinel/sdk.js";

function makeGenerator(ua, cores, language, languages, timezone, screenW, screenH) {
  const initialPerformance = 350.0 + Math.random() * 2200.0;
  const sw = Number(screenW) || 1920;
  const sh = Number(screenH) || 1080;
  return {
    ua,
    cores: cores || 16,
    language: language || "en-US",
    languages: languages.slice(),
    timezone: timezone || "America/Chicago",
    sid: uuidv4(),
    heapLimit: 4395630592,
    // 与真实浏览器一致：screen.width + screen.height（指纹数组 [0]）
    screenNum: sw + sh,
    nine: 0,
    loadTs: Date.now() - initialPerformance,
    initialPerformance,
    startedAt: Date.now(),
    probeNav: "getBattery" + SEP + "function getBattery() { [native code] }",
    reactKey: "location",
    eventName: "onbeforeunload",
  };
}

function configArray(g) {
  const perfNow = g.initialPerformance + Math.max(0, Date.now() - g.startedAt);
  const now = new Date();
  let offsetMinutes = 0;
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: g.timezone,
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
      hourCycle: "h23",
    }).formatToParts(now).reduce((out, part) => {
      if (part.type !== "literal") out[part.type] = Number(part.value);
      return out;
    }, {});
    const localAsUtc = Date.UTC(
      parts.year, parts.month - 1, parts.day,
      parts.hour, parts.minute, parts.second
    );
    offsetMinutes = Math.round((localAsUtc - now.getTime()) / 60000);
  } catch (_) {}
  const d = new Date(now.getTime() + offsetMinutes * 60000);
  const wd = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d.getUTCDay()];
  const mo = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getUTCMonth()];
  const p2 = (n) => (n < 10 ? "0" : "") + n;
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const offset = Math.abs(offsetMinutes);
  const tstr =
    `${wd} ${mo} ${p2(d.getUTCDate())} ${d.getUTCFullYear()} ` +
    `${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}:${p2(d.getUTCSeconds())} ` +
    `GMT${sign}${p2(Math.floor(offset / 60))}${p2(offset % 60)} (${g.timezone})`;
  return [
    g.screenNum, // 0
    tstr, // 1
    g.heapLimit, // 2
    0, // 3 PoW 计数器
    g.ua, // 4
    ANS_SDK_URL, // 5
    null, // 6
    g.language, // 7
    g.languages.join(","), // 8
    g.nine, // 9
    g.probeNav, // 10
    g.reactKey, // 11
    g.eventName, // 12
    perfNow, // 13
    g.sid, // 14
    "", // 15
    g.cores, // 16
    g.loadTs, // 17
    0, 0, 0, 0, 0, 0, 0, // 18..24
  ];
}

const MAX_ATTEMPTS = 500000;
const ERR_PREFIX = "wQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D";

function solvePoW(g, seed, difficulty) {
  if (!difficulty) difficulty = "0";
  const data = configArray(g);
  const seedB = Buffer.from(seed, "ascii");
  const dl = difficulty.length;
  const startedAt = Date.now();
  for (let i = 0; i < MAX_ATTEMPTS; i++) {
    data[3] = i;
    data[9] = Math.round(Date.now() - startedAt);
    const payload = b64Compact(data);
    const h = fnv1a32(Buffer.concat([seedB, Buffer.from(payload, "ascii")]));
    const hex = h.toString(16).padStart(8, "0");
    const cmpLen = Math.min(dl, hex.length);
    if (hex.slice(0, cmpLen) <= difficulty.slice(0, cmpLen)) {
      return "gAAAAAB" + payload + "~S";
    }
  }
  return "gAAAAAB" + ERR_PREFIX + b64Compact(null) + "~S";
}

function makeFetch(identity, cookieHeader, fetchImpl, sentinelOrigin, frameUrl) {
  return function (url, opts) {
    opts = opts || {};
    let u = String(url);
    if (u.indexOf("/backend-api/sentinel/req") !== -1) {
      u = sentinelOrigin + "/backend-api/sentinel/req";
    } else if (u.charAt(0) === "/") {
      u = sentinelOrigin + u;
    }
    const headers = {
      "content-type": "text/plain;charset=UTF-8",
      origin: sentinelOrigin,
      referer: frameUrl,
      accept: "*/*",
    };
    const entries = opts.headers && typeof opts.headers.entries === "function"
      ? Array.from(opts.headers.entries())
      : (Array.isArray(opts.headers) ? opts.headers : Object.entries(opts.headers || {}));
    for (const [name, value] of entries) headers[String(name).toLowerCase()] = String(value);
    // Browser identity and its cookie jar remain bound even if the SDK supplies
    // differently cased headers or a stale generated Client Hints value.
    for (const name of Object.keys(headers)) {
      if (name.startsWith("sec-ch-ua") || name === "cookie") delete headers[name];
    }
    headers["user-agent"] = identity.ua;
    headers["accept-language"] = identity.accept_language;
    for (const [name, value] of Object.entries(identity.client_hints || {})) {
      headers[String(name).toLowerCase()] = String(value);
    }
    if (cookieHeader) headers.cookie = cookieHeader;
    const fopts = { method: opts.method || "GET", headers };
    if (opts.body != null) fopts.body = opts.body;
    return fetchImpl(u, fopts);
  };
}

function transportError(message) {
  const error = new Error(message);
  error.identityError = true;
  return error;
}

function curlResult(result, impersonate) {
  if (result && result.error) {
    const error = new Error(String(result.error));
    error.identityError = !!result.identity_error;
    throw error;
  }
  if (!result || result.impersonate !== impersonate) {
    throw transportError("Sentinel curl response has a conflicting TLS identity");
  }
  const status = Number(result.status || 0);
  const body = String(result.body || "");
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: () => null },
    text: async () => body,
    json: async () => JSON.parse(body),
  };
}

/* ── 常驻 curl 助手（可选加速）────────────────────────────────────────
 * Requests can reuse a resident Python(curl_cffi) helper after an offline probe.
 * Socket/protocol failures use the same target in a one-shot helper; explicit
 * identity failures stop before an upstream request.
 */
function curlDaemonSockets() {
  const explicit = String(process.env.SENTINEL_CURL_DAEMON_SOCKET || "").trim();
  if (explicit) {
    return explicit.split(",").map((s) => s.trim()).filter((s) => s && fs.existsSync(s));
  }
  const dir = String(process.env.SENTINEL_CURL_DAEMON_DIR || "/run/tilian").trim();
  if (!dir) return [];
  try {
    return fs.readdirSync(dir)
      .filter((name) => /^sentinel-curl-\d+\.sock$/.test(name))
      .sort()
      .map((name) => path.join(dir, name));
  } catch (_) {
    return [];
  }
}

let curlDaemonCursor = 0;

function callCurlDaemon(socketPath, payload) {
  const net = require("net");
  return new Promise((resolve, reject) => {
    let settled = false;
    const chunks = [];
    let sock;
    try {
      sock = net.connect(socketPath);
    } catch (e) {
      reject(e);
      return;
    }
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { sock.destroy(); } catch (_) {}
      reject(new Error("resident curl timeout"));
    }, 130000);
    if (timer.unref) timer.unref();
    sock.on("connect", () => {
      try {
        sock.end(JSON.stringify(payload));
      } catch (e) {
        if (!settled) { settled = true; clearTimeout(timer); reject(e); }
      }
    });
    sock.on("data", (d) => chunks.push(d));
    sock.on("error", (e) => {
      if (settled) return;
      settled = true; clearTimeout(timer);
      reject(e);
    });
    sock.on("close", () => {
      if (settled) return;
      settled = true; clearTimeout(timer);
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
      } catch (e) {
        reject(e);
      }
    });
  });
}

function curlDaemonCursorSafe() {
  curlDaemonCursor = (curlDaemonCursor + 1) % 1000000;
  return curlDaemonCursor;
}

function residentCurlFetch(payload) {
  const sockets = curlDaemonSockets();
  if (!sockets.length) return null;
  const socketPath = sockets[curlDaemonCursorSafe() % sockets.length];
  // Probe without a URL first: an older daemon must never send the request
  // using its historical fixed TLS profile before noticing this protocol.
  return callCurlDaemon(socketPath, {
    validate_only: true,
    impersonate: payload.impersonate,
    transport: payload.transport,
  }).then((probe) => {
    if (probe && probe.identity_error) throw transportError(String(probe.error));
    if (probe && probe.validated && probe.impersonate !== payload.impersonate) {
      throw transportError("Sentinel curl daemon has a conflicting TLS identity");
    }
    if (!probe || !probe.validated) {
      throw new Error("Sentinel curl daemon needs the identity transport protocol");
    }
    return callCurlDaemon(socketPath, payload);
  }).then((result) => curlResult(result, payload.impersonate));
}

function makePythonCurlFetch(proxy, impersonate, identity, transport) {
  const { spawn } = require("child_process");
  const helper = path.join(__dirname, "sentinel_curl_fetch.py");
  const python = resolvePython();
  function spawnCurlFetch(payload) {
    return new Promise((resolve, reject) => {
      const child = spawn(python, [helper], {
        stdio: ["pipe", "pipe", "pipe"],
        env: { ...process.env, SENTINEL_CURL_DAEMON_SOCKET: "" },
      });
      const stdout = [];
      const stderr = [];
      child.stdout.on("data", (chunk) => stdout.push(chunk));
      child.stderr.on("data", (chunk) => stderr.push(chunk));
      child.on("error", reject);
      child.on("close", (code) => {
        if (code !== 0) {
          reject(new Error(Buffer.concat(stderr).toString("utf8").slice(0, 500) || `python curl exit ${code}`));
          return;
        }
        try {
          resolve(curlResult(JSON.parse(Buffer.concat(stdout).toString("utf8")), impersonate));
        } catch (error) {
          reject(error);
        }
      });
      child.stdin.end(JSON.stringify(payload));
    });
  }

  return function pythonCurlFetch(url, opts) {
    opts = opts || {};
    const payload = {
      url: String(url),
      method: opts.method || "GET",
      headers: opts.headers || {},
      body: opts.body == null ? null : String(opts.body),
      proxy,
      impersonate,
      identity,
      transport,
      timeout: 120,
    };
    const viaDaemon = residentCurlFetch(payload);
    if (!viaDaemon) return spawnCurlFetch(payload);
    return viaDaemon.catch((error) => {
      if (error.identityError) throw error;
      return spawnCurlFetch(payload);
    });
  };
}

function readIdentity(args) {
  const identity = args.identity;
  const transport = args.transport;
  if (!identity || typeof identity !== "object" || Array.isArray(identity)
      || !transport || !args.impersonate || transport.impersonate !== args.impersonate) {
    throw transportError("Sentinel requires a matching browser and TLS identity");
  }
  const ua = String(identity.ua || "");
  if (!ua || (args.ua != null && args.ua !== ua)) {
    throw transportError("Sentinel User-Agent conflicts with the session identity");
  }
  const version = transport.family === "chromium"
    ? ua.match(/(?:Chrome|Chromium|CriOS)\/(\d+)/)
    : (transport.family === "firefox" ? ua.match(/(?:Firefox|FxiOS)\/(\d+)/) : null);
  const targetFamily = transport.family === "chromium" ? "chrome" : "firefox";
  const expectedTarget = targetFamily === "chrome" && transport.major === 133
    ? "chrome133a" : `${targetFamily}${transport.major}`;
  if (!version || Number(version[1]) !== transport.major || args.impersonate !== expectedTarget) {
    throw transportError("Sentinel TLS transport conflicts with the browser version");
  }
  if (identity.device_id && identity.device_id !== args.deviceId) {
    throw transportError("Sentinel device ID conflicts with the session identity");
  }
  const language = identity.locale || (identity.languages || [])[0] || "en-US";
  const languages = identity.languages === undefined ? [language] : identity.languages;
  if (!Array.isArray(languages) || !languages.length || languages.some((value) => typeof value !== "string" || !value)) {
    throw transportError("Sentinel browser languages are invalid");
  }
  const timezone = identity.timezone || "America/Chicago";
  try { new Intl.DateTimeFormat("en-US", { timeZone: timezone }).format(); }
  catch (_) { throw transportError("Sentinel browser timezone is invalid"); }
  const hints = {};
  for (const [name, value] of Object.entries(identity.client_hints || {})) {
    if (!name.toLowerCase().startsWith("sec-ch-ua") || typeof value !== "string") {
      throw transportError("Sentinel Client Hints are invalid");
    }
    hints[name.toLowerCase()] = value;
  }
  if (transport.family === "firefox" && Object.keys(hints).length) {
    throw transportError("Sentinel Firefox identity contains Chromium Client Hints");
  }
  for (const name of ["sec-ch-ua", "sec-ch-ua-full-version-list"]) {
    const brands = String(hints[name] || "").matchAll(/"([^"\r\n]+)"\s*;\s*v="([\d.]+)"/g);
    for (const match of brands) {
      if (["chromium", "google chrome", "chrome"].includes(match[1].toLowerCase())
          && Number(match[2].split(".")[0]) !== transport.major) {
        throw transportError("Sentinel Client Hints conflict with the browser version");
      }
    }
  }
  if (hints["sec-ch-ua-full-version"]
      && Number(hints["sec-ch-ua-full-version"].replace(/"/g, "").split(".")[0]) !== transport.major) {
    throw transportError("Sentinel Client Hints conflict with the browser version");
  }
  function number(name, fallback, zero = false) {
    const value = identity[name] === undefined ? fallback : Number(identity[name]);
    if (!Number.isFinite(value) || (zero ? value < 0 : value <= 0)) {
      throw transportError("Sentinel browser field is invalid: " + name);
    }
    return value;
  }
  const screenW = number("screen_w", 1920);
  const screenH = number("screen_h", 1080);
  const availW = number("avail_w", screenW);
  const availH = number("avail_h", screenH - 48);
  return {
    identity: {
      ...identity, ua, locale: language, languages: languages.slice(), timezone,
      accept_language: identity.accept_language === undefined ? languages.join(",") : identity.accept_language,
      client_hints: hints,
    },
    metadata: args.metadata || {},
    transport,
    screenW, screenH, availW, availH,
    viewportW: number("viewport_w", availW), viewportH: number("viewport_h", availH),
    dpr: number("dpr", 1), memory: number("memory", 8), cores: number("cores", 8),
    maxTouch: number("max_touch_points", 0, true),
    colorDepth: number("color_depth", 24), pixelDepth: number("pixel_depth", 24),
  };
}

// Each call creates a fresh VM and keeps its recorded identity in closures.
async function handleRequest(raw) {
  let args;
  try {
    args = JSON.parse(raw || "{}");
  } catch (e) {
    return JSON.stringify({ error: "bad args json: " + e.message });
  }

  let browser;
  try { browser = readIdentity(args); }
  catch (error) { return JSON.stringify({ error: error.message, identity_error: true }); }
  const { identity, metadata, transport, cores, screenW, screenH, availW, availH,
    viewportW, viewportH, dpr, memory, maxTouch, colorDepth, pixelDepth } = browser;
  const ua = identity.ua;
  const language = identity.locale;
  const languages = identity.languages;
  const timezone = identity.timezone;
  const deviceId = args.deviceId || "";
  const flow = args.flow || "oauth_create_account";
  const proxy = args.proxy || "";
  const version = args.version || "20260219f9f6";
  const pageUrl = args.pageUrl || "https://auth.openai.com/about-you";
  const cookieHeader = args.cookieHeader || "";
  const sentinelOrigin = args.sentinelOrigin || "https://chatgpt.com";
  const platform = identity.platform || "Win32";
  const frameUrl = `${sentinelOrigin}/backend-api/sentinel/frame.html?sv=${version}`;
  // Direct, HTTP proxy, SOCKS and resident paths share this exact curl target.
  const fetchImpl = makePythonCurlFetch(proxy, args.impersonate, identity, transport);

  const assetsDir = __dirname;
  const bootstrapSrc = fs.readFileSync(path.join(assetsDir, "sentinel_bootstrap.js"), "utf8");
  const sdkSrc = fs.readFileSync(path.join(assetsDir, "sentinel_sdk.js"), "utf8");

  // Node 的 crypto/navigator/performance/self 是只读全局，会和 bootstrap 的赋值冲突。
  // 用独立 vm 沙箱（全新 global），只注入 sdk 实际需要的 host 能力。
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    queueMicrotask,
    fetch: makeFetch(identity, cookieHeader, fetchImpl, sentinelOrigin, frameUrl),
    TextEncoder,
    TextDecoder,
    btoa: (s) => Buffer.from(String(s), "latin1").toString("base64"),
    atob: (s) => Buffer.from(String(s), "base64").toString("latin1"),
    crypto: globalThis.crypto, // webcrypto：subtle + getRandomValues + randomUUID
    URL,
    URLSearchParams,
    __UA__: ua,
    __CORES__: cores,
    __SDK_URL__: `${sentinelOrigin}/sentinel/${version}/sdk.js`,
    __SEED_DID_KEY__: "oai-did",
    __SEED_DID_VAL__: deviceId,
    __PAGE_URL__: pageUrl,
    __LANGUAGE__: language,
    __LANGUAGES__: languages,
    __TIMEZONE__: timezone,
    __COOKIE_HEADER__: cookieHeader,
    __PLATFORM__: platform,
    __USER_AGENT_METADATA__: metadata,
    __BROWSER_FAMILY__: transport.family,
    __SCREEN_W__: screenW,
    __SCREEN_H__: screenH,
    __AVAIL_W__: availW,
    __AVAIL_H__: availH,
    __VIEWPORT_W__: viewportW,
    __VIEWPORT_H__: viewportH,
    __DPR__: dpr,
    __MEMORY__: memory,
    __MAX_TOUCH__: maxTouch,
    __COLOR_DEPTH__: colorDepth,
    __PIXEL_DEPTH__: pixelDepth,
  };
  vm.createContext(sandbox);

  try {
    vm.runInContext(bootstrapSrc, sandbox, { filename: "sentinel_bootstrap.js" });
  } catch (e) {
    return JSON.stringify({ error: "bootstrap: " + ((e && e.stack) || e) });
  }
  try {
    vm.runInContext(sdkSrc + "\n;globalThis.__SENTINEL_SDK__ = SentinelSDK;", sandbox, { filename: "sentinel_sdk.js" });
  } catch (e) {
    return JSON.stringify({ error: "sdk: " + ((e && e.stack) || e) });
  }

  const SDK = sandbox.__SENTINEL_SDK__;
  if (!SDK || typeof SDK.__proto2 !== "function") {
    return JSON.stringify({ error: "sdk.__proto2 未定义" });
  }

  let rawDriver;
  try {
    const p = SDK.__proto2(flow);
    rawDriver = await Promise.resolve(p);
  } catch (e) {
    return JSON.stringify({ error: "proto2: " + (e && e.stack || e), identity_error: !!(e && e.identityError) });
  }

  let rd;
  try {
    rd = JSON.parse(String(rawDriver));
  } catch (e) {
    return JSON.stringify({ error: "driver decode: " + e.message, raw: String(rawDriver).slice(0, 300) });
  }

  if (!rd.c) {
    return JSON.stringify({ error: "driver 无 c", soErr: rd.soErr || "", raw: String(rawDriver).slice(0, 300) });
  }

  const g = makeGenerator(ua, cores, language, languages, timezone, screenW, screenH);
  let p;
  if (rd.powReq && rd.seed) {
    p = solvePoW(g, rd.seed, rd.diff);
  } else {
    const data0 = configArray(g);
    data0[3] = 1;
    p = "gAAAAAB" + b64Compact(data0) + "~S";
  }

  const mainTok = JSON.stringify({ p, t: rd.t || "", c: rd.c, id: deviceId, flow });
  let so = "";
  if (rd.so) {
    so = JSON.stringify({ so: rd.so, c: rd.c, id: deviceId, flow });
  }

  const out = JSON.stringify({
    main: mainTok,
    so,
    soErr: rd.soErr || "",
    powReq: !!rd.powReq,
    hasT: !!rd.t,
    hasSo: !!rd.so,
  });

  return out;
}

/* ═══════════ 运行模式 ═══════════
 * 一次性模式（默认）：从 stdin 读一个请求、写到 stdout、退出 —— 与历史行为完全一致。
 * 常驻模式（SENTINEL_DAEMON_SOCKET=/path/to.sock）：进程复用，省掉每次 mint 冷启动
 *   一个 62MB Node 进程的开销。
 *
 * 隔离性保证：每次请求都会重新 makeGenerator()（随机 initialPerformance / sid /
 *   startedAt 全部重新生成）并 vm.createContext() 建全新沙箱，
 *   因此指纹状态与「全新进程」逐字段等价，不会产生跨账号相关性。
 */
async function runOnce() {
  const raw = await readStdin();
  const out = await handleRequest(raw);
  await new Promise((r) => process.stdout.write(out, r));
  // 兜底：若仍有 ref 句柄卡住事件循环，2s 后硬退出（unref 不阻塞正常退出）。
  setTimeout(() => process.exit(0), 2000).unref();
}

module.exports = { handleRequest };
if (require.main === module) {
  const daemonSocket = String(process.env.SENTINEL_DAEMON_SOCKET || "").trim();
  if (daemonSocket) {
    require("./sentinel_daemon.js").serve(handleRequest, daemonSocket);
  } else {
    runOnce().catch((e) => {
      process.stdout.write(JSON.stringify({ error: "fatal: " + ((e && e.stack) || e) }), () => process.exit(1));
    });
  }
}
