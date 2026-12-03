"use strict";

// Run the real bridge and bootstrap, replace only SDK code and network transports.
// No Sentinel SDK file is loaded and no network-capable module reaches the VM.
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { EventEmitter } = require("events");
const { webcrypto } = require("crypto");
const config = JSON.parse(fs.readFileSync(0, "utf8"));
const assets = path.resolve(__dirname, "../../packages/core/src/gss_core/sentinel_assets");
const bridgePath = path.join(assets, "sentinel_bridge.js");
const calls = [];
const spawned = [];
let sdkLoads = 0;
const sdk = `
var SentinelSDK = {
  __proto2: async function () {
    const winter = new Date("2024-01-15T00:00:00Z");
    const summer = new Date("2024-07-15T00:00:00Z");
    const local = new Date(2024, 0, 15, 8, 0, 0);
    const changed = new Date("2024-01-15T00:00:00Z");
    changed.setHours(9);
    const high = navigator.userAgentData ? await navigator.userAgentData.getHighEntropyValues([
      "platformVersion", "architecture", "bitness", "model", "fullVersionList", "uaFullVersion"
    ]) : null;
    await fetch("/backend-api/sentinel/req", {
      method: "POST", body: "offline-fixture-body",
      headers: { "User-Agent": "stale-sdk-UA", "SEC-CH-UA": '"Stale";v="99"',
        "Sec-CH-UA-Model": '"stale-model"', "Accept-Language": "stale-language", Cookie: "stale-cookie=1" }
    });
    const observed = {
      ua: navigator.userAgent, platform: navigator.platform, vendor: navigator.vendor,
      language: navigator.language, languages: navigator.languages, cores: navigator.hardwareConcurrency,
      memory: navigator.deviceMemory, touch: navigator.maxTouchPoints,
      uaData: navigator.userAgentData ? navigator.userAgentData.toJSON() : null, high,
      screen: screen, viewport: [innerWidth, innerHeight], visualViewport: visualViewport,
      dpr: devicePixelRatio, cookie: document.cookie,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      explicitTimezone: new Intl.DateTimeFormat("en-US", { timeZone: "UTC" }).resolvedOptions().timeZone,
      winterOffset: winter.getTimezoneOffset(), summerOffset: summer.getTimezoneOffset(),
      winterHour: winter.getHours(), winterDay: winter.getDate(), winterText: winter.toString(),
      localizedTime: winter.toLocaleTimeString("en-GB", { hour12: false }),
      dateFunction: Date(), localEpoch: local.getTime(), changedHour: changed.getHours(),
      parsedLocal: Date.parse("2024-01-15T08:00:00"),
      stringLocal: new Date("2024-01-15T08:00:00").getTime(),
      explicitUTC: new Date("2024-01-15T08:00:00Z").getTime(),
      hasChrome: typeof chrome !== "undefined"
    };
    return JSON.stringify({ c: "offline-challenge", t: JSON.stringify(observed), so: "offline-so", powReq: false });
  }
};
`;

function response(payload, via) {
  calls.push({ via, payload });
  if (payload.validate_only) {
    if (config.mode === "old-daemon") return { error: "URL is empty" };
    if (config.mode === "reject-daemon") return { error: "TLS target unavailable", identity_error: true };
    if (config.mode === "conflicting-daemon") return { validated: true, impersonate: "chrome136" };
    return { validated: true, impersonate: payload.impersonate };
  }
  if (config.mode === "reject-process") return { error: "TLS target unavailable", identity_error: true };
  return { status: 200, body: "{}", impersonate: payload.impersonate };
}

const fakeFs = {
  readFileSync(file, encoding) {
    if (file === path.join(assets, "sentinel_sdk.js")) { sdkLoads++; return sdk; }
    if (file === path.join(assets, "sentinel_bootstrap.js")) return fs.readFileSync(file, encoding);
    throw new Error("Unexpected file read in bridge: " + file);
  },
  existsSync(file) { return file === "/offline/sentinel.sock" && config.mode.includes("daemon"); },
  readdirSync() { return []; },
};
const fakeChildProcess = {
  spawn(binary, argv, options) {
    spawned.push({ binary, argv, daemonSocket: options.env.SENTINEL_CURL_DAEMON_SOCKET });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.stdin = { end(raw) {
      const result = response(JSON.parse(raw), "process");
      queueMicrotask(() => {
        child.stdout.emit("data", Buffer.from(JSON.stringify(result)));
        child.emit("close", 0);
      });
    } };
    return child;
  },
};
const fakeNet = {
  connect(socketPath) {
    if (socketPath !== "/offline/sentinel.sock") throw new Error("Unexpected socket path");
    const socket = new EventEmitter();
    socket.destroy = () => {};
    socket.end = (raw) => {
      const result = response(JSON.parse(raw), "daemon");
      queueMicrotask(() => {
        socket.emit("data", Buffer.from(JSON.stringify(result)));
        socket.emit("close");
      });
    };
    queueMicrotask(() => socket.emit("connect"));
    return socket;
  },
};
const dependencies = { fs: fakeFs, path, vm, crypto: require("crypto"), child_process: fakeChildProcess, net: fakeNet };
function isolatedRequire(name) {
  if (!(name in dependencies)) throw new Error("Unexpected dependency: " + name);
  return dependencies[name];
}
const moduleRecord = { exports: {} };
const fakeProcess = { env: {
  PYTHON_BIN: "offline-python",
  SENTINEL_CURL_DAEMON_SOCKET: config.mode.includes("daemon") ? "/offline/sentinel.sock" : "",
  SENTINEL_CURL_DAEMON_DIR: "/offline/none",
}, platform: process.platform };
const context = {
  module: moduleRecord, require: isolatedRequire, process: fakeProcess,
  __dirname: assets, console, Buffer, URL, URLSearchParams, TextEncoder, TextDecoder,
  crypto: webcrypto, setTimeout, clearTimeout, setInterval, clearInterval, queueMicrotask,
};
vm.runInNewContext(fs.readFileSync(bridgePath, "utf8"), context, { filename: bridgePath });
const inputs = config.payloads || [config.payload];
Promise.all(inputs.map((input) => moduleRecord.exports.handleRequest(JSON.stringify(input))))
  .then((outputs) => process.stdout.write(JSON.stringify({ results: outputs.map(JSON.parse), calls, spawned, sdkLoads, hostTZ: process.env.TZ })))
  .catch((error) => { process.stderr.write(String(error.stack)); process.exitCode = 1; });
