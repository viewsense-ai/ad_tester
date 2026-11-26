/* global chrome, requestRecording */
const API = "http://127.0.0.1:8000/api/extension-searches/";
let activeJob = null;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function bounded(operation, milliseconds = 2000) {
  let timer;
  try {
    return await Promise.race([operation, new Promise((resolve, reject) => {
      timer = setTimeout(() => {
        const error = new Error("Chrome did not finish the browser operation within its time limit.");
        error.code = "BROWSER_OPERATION_TIMEOUT";
        reject(error);
      }, milliseconds);
    })]);
  } finally { clearTimeout(timer); }
}

function inspectScript(options) {
  // Heavy publisher pages may keep loading ads indefinitely. Inspect the current
  // document now instead of queuing injection until Chrome considers it idle.
  return bounded(chrome.scripting.executeScript({...options, injectImmediately: true}), 2000);
}

async function readFrame(job, frame) {
  try {
    const [injection] = await inspectScript({target: {tabId: job.tabId, documentIds: [frame.documentId]}, world: "MAIN",
      func: ids => window.__viewSenseExtension.inspect(ids), args: [job.ids]});
    if (injection?.documentId === frame.documentId && injection.result) return {
      ...injection.result, frame_id: frame.frameId, document_id: frame.documentId, parent: frame.parentFrameId
    };
  } catch { /* This frame provides no evidence when it cannot be inspected. */ }
  return null;
}

async function api(job, path, body) {
  const response = await fetch(API + job.id + path, {
    method: body === undefined ? "GET" : "POST",
    headers: {"Content-Type": "application/json", "Authorization": "Bearer " + job.token},
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(15000)
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error?.message || "The extension API request failed.");
    error.code = result.error?.code;
    throw error;
  }
  return result;
}

function allowedSender(sender) {
  try {
    const url = new URL(sender.url);
    return sender.tab && ["http://localhost:3000", "http://127.0.0.1:3000"].includes(url.origin) && url.pathname === "/sites";
  } catch { return false; }
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (!allowedSender(sender)) return false;
  if (message.action === "ping") {
    respond({ok: true, version: chrome.runtime.getManifest().version, recording_supported: true, automatic_recording: true, recording_duration_seconds: 8});
    return false;
  }
  if (message.action !== "start" || activeJob) {
    respond({ok: false, error: "An extension search is already running."});
    return false;
  }
  if (!/^[a-f0-9-]{36}$/.test(message.job?.id || "") || !/^[A-Za-z0-9_-]{40,100}$/.test(message.job?.token || "")) {
    respond({ok: false, error: "The extension search ticket is invalid."});
    return false;
  }
  const job = {...message.job, appTabId: sender.tab.id, windowId: sender.tab.windowId,
    requests: new Map(), injected: new Set(), generation: 0, attempts: [], cancelled: false};
  activeJob = job;
  run(job).catch(async error => {
    // Never report arbitrary exception strings, which may contain URLs or credentials.
    const code = /^[A-Z_]{1,60}$/.test(error.code || "") ? error.code : "CAPTURE_FAILED";
    const last = job.attempts[job.attempts.length - 1];
    if (last) { last.outcome = "incomplete"; last.reason = `The capture could not be saved (${code}).`; }
    try { await api(job, "/finish", {status: "incomplete", attempts: job.attempts}); } catch { /* The UI also has a bounded timeout. */ }
  }).finally(async () => {
    if (job.rules) await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: job.rules}).catch(() => {});
    try {
      const tabs = await bounded(chrome.tabs.query({active: true, windowId: job.windowId}));
      if (tabs[0]?.id === job.tabId) await bounded(chrome.tabs.update(job.appTabId, {active: true}));
    } catch { /* The user may have closed either owned tab. */ }
    activeJob = null;
  });
  respond({ok: true});
  return false;
});

// Only metadata for this search's owned tab is observed. No cookies or auth headers.
chrome.webRequest.onBeforeRequest.addListener(details => {
  const job = activeJob;
  if (!job || details.tabId !== job.tabId) return;
  if (details.type !== "main_frame") {
    const url = new URL(details.url);
    if (!url.hostname.endsWith(".viewsense.ai") || !url.pathname.startsWith("/api/v1/request/") || job.requests.size >= 160) return;
  }
  job.requests.set(details.requestId, {visit_id: job.visitId, frame_id: details.frameId,
    document_id: details.documentId, url: details.url, type: details.type, status: null});
}, {urls: ["<all_urls>"]});

chrome.webRequest.onHeadersReceived.addListener(details => {
  const job = activeJob;
  const record = job?.requests.get(details.requestId);
  if (!job || details.tabId !== job.tabId || !record) return;
  record.challenge = details.responseHeaders?.some(header => header.name.toLowerCase() === "cf-mitigated" && header.value === "challenge");
  record.status = details.statusCode;
  if (details.type === "main_frame" && record.visit_id === job.visitId) job.mainResponse = record;
}, {urls: ["<all_urls>"]}, ["responseHeaders"]);

chrome.webRequest.onCompleted.addListener(details => {
  const job = activeJob;
  const record = job?.requests.get(details.requestId);
  if (!job || details.tabId !== job.tabId || !record) return;
  record.status = details.statusCode;
  record.document_id = details.documentId || record.document_id;
  record.completed = true;
}, {urls: ["<all_urls>"]});

chrome.webNavigation.onCommitted.addListener(details => {
  const job = activeJob;
  if (job?.tabId !== details.tabId) return;
  job.generation += 1;
  job.frameDocuments = job.frameDocuments || new Map();
  if (details.frameId === 0) {
    job.frameDocuments.clear();
    job.mainDocument = {url: details.url, documentId: details.documentId};
  }
  if (details.documentId) job.frameDocuments.set(details.frameId, {
    frameId: details.frameId, parentFrameId: details.parentFrameId,
    documentId: details.documentId, url: details.url
  });
});
chrome.webNavigation.onDOMContentLoaded.addListener(details => {
  const job = activeJob;
  if (job?.tabId === details.tabId && details.frameId === 0 &&
      job.mainDocument?.documentId === details.documentId) job.ready = true;
});
chrome.tabs.onRemoved.addListener(tabId => {
  if (activeJob?.tabId === tabId) activeJob.cancelled = true;
});

function expired(job) { return job.cancelled || Date.now() >= job.deadline; }

async function rules(job, home) {
  const origins = new Set([new URL(home).origin]);
  const url = new URL(home);
  url.hostname = url.hostname.startsWith("www.") ? url.hostname.slice(4) : "www." + url.hostname;
  try { await api(job, "/check-url", {url: url.href}); origins.add(url.origin); } catch { /* No unvalidated alternate origin is allowed. */ }
  const list = [{id: 800001, priority: 1, action: {type: "block"},
    condition: {tabIds: [job.tabId], resourceTypes: ["main_frame"], urlFilter: "|http"}}];
  let id = 800002;
  for (const origin of origins) {
    list.push({id: id++, priority: 2, action: {type: "allow"}, condition: {
      tabIds: [job.tabId], resourceTypes: ["main_frame"],
      regexFilter: "^" + origin.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/"}});
  }
  list.push({id: id++, priority: 50, action: {type: "block"}, condition: {tabIds: [job.tabId],
    regexFilter: "^https?://(localhost|[^/]+\\.(local|internal)|127\\.[0-9.]+|10\\.[0-9.]+|192\\.168\\.[0-9.]+|169\\.254\\.[0-9.]+|172\\.(1[6-9]|2[0-9]|3[01])\\.[0-9.]+|\\[::1\\])([:/]|$)"}});
  job.rules = list.map(rule => rule.id);
  // Recover only this extension's fixed rule IDs after an interrupted worker run.
  await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: [800001, 800002, 800003, 800004, 800005], addRules: list});
}

async function collect(job) {
  // Navigation events already identify the committed documents. Querying tabs or
  // frames again can stall while a publisher is still loading third-party ads.
  const documents = job.frameDocuments?.size ? Array.from(job.frameDocuments.values())
    : await bounded(chrome.webNavigation.getAllFrames({tabId: job.tabId}));
  const relevant = new Set([0]);
  // The mandatory exact network signal identifies which frames deserve time
  // before unrelated ads. Include their ancestors for visibility verification.
  for (const document of documents || []) {
    if (!matchingNetwork(job, {frame_id: document.frameId, document_id: document.documentId})) continue;
    let current = document;
    for (let depth = 0; current && depth < 8; depth++) {
      relevant.add(current.frameId);
      current = (documents || []).find(parent => parent.frameId === current.parentFrameId);
    }
  }
  const frames = (documents || []).sort((a, b) =>
    Number(relevant.has(b.frameId)) - Number(relevant.has(a.frameId)) || a.frameId - b.frameId).slice(0, 30);
  const deadline = Math.min(job.deadline, Date.now() + 4000);
  const results = new Map();
  // Read the publisher before touching unrelated ad frames. Keep this observation
  // if a later child stalls; never carry it into another collect or document.
  const root = frames.find(frame => frame.frameId === 0);
  if (root && !expired(job)) {
    try {
      if (!job.injected.has(root.documentId)) {
        await inspectScript({target: {tabId: job.tabId, documentIds: [root.documentId]},
          world: "MAIN", files: ["inspector.bundle.js"]});
        job.injected.add(root.documentId);
      }
      const observed = await readFrame(job, root);
      if (observed) results.set(0, observed);
    } catch { /* Remaining accessible frames can still be inspected. */ }
  }
  for (const frame of frames) {
    if (expired(job) || Date.now() >= deadline) break;
    try {
      if (!job.injected.has(frame.documentId)) {
        await inspectScript({target: {tabId: job.tabId, documentIds: [frame.documentId]},
          world: "MAIN", files: ["inspector.bundle.js"]});
        job.injected.add(frame.documentId);
      }
    } catch { /* Inaccessible frames remain unverified; never replace them with root-frame evidence. */ }
  }
  for (const frame of frames) {
    if (frame.frameId === 0 || expired(job) || Date.now() >= deadline || !job.injected.has(frame.documentId)) continue;
    try {
      await inspectScript({target: {tabId: job.tabId, documentIds: [frame.documentId]}, world: "MAIN",
        func: (frameId, documentId) => window.parent.postMessage({type: "viewsense-frame-map", frame_id: frameId, document_id: documentId}, "*"),
        args: [frame.frameId, frame.documentId]});
    } catch { /* No ancestor mapping means no evidence from this frame. */ }
  }
  await delay(80);
  for (const frame of frames) {
    if (expired(job)) break;
    if (!job.injected.has(frame.documentId)) continue;
    if (frame.frameId !== 0 && Date.now() >= deadline) continue;
    if (Date.now() >= deadline && results.has(0)) break;
    const observed = await readFrame(job, frame);
    if (observed) results.set(frame.frameId, observed);
  }
  return results;
}

function mediaInFrame(frames, frameId, documentId, depth = 0) {
  const frame = frames.get(frameId);
  if (!frame || frame.document_id !== documentId || depth > 3) return false;
  if (frame.media_loaded) return true;
  return frame.frames.some(child => child.visible && mediaInFrame(frames, child.frame_id, child.document_id, depth + 1));
}

function ancestorsVisible(frames, frame) {
  for (let depth = 0; frame.frame_id !== 0 && depth < 8; depth++) {
    const parent = frames.get(frame.parent);
    if (!parent?.frames.some(child => child.frame_id === frame.frame_id && child.document_id === frame.document_id && child.visible)) return false;
    frame = parent;
  }
  return frame.frame_id === 0;
}

function matchingNetwork(job, frame) {
  return Array.from(job.requests.values()).find(record => {
    try {
      const url = new URL(record.url);
      return record.completed && record.visit_id === job.visitId && record.frame_id === frame.frame_id &&
        record.document_id === frame.document_id && record.status >= 200 && record.status < 300 && !record.challenge &&
        url.protocol === "https:" && url.hostname.endsWith(".viewsense.ai") && url.pathname.startsWith("/api/v1/request/") &&
        (url.searchParams.get("pub_id") || url.searchParams.get("publisher_id")) === job.ids.publisherId &&
        url.searchParams.get("slotid") === job.ids.slotId;
    } catch { return false; }
  });
}

function target(job, frames) {
  for (const frame of frames.values()) {
    const network = matchingNetwork(job, frame);
    if (!network || !ancestorsVisible(frames, frame)) continue;
    for (const candidate of frame.candidates) {
      const state = candidate.state;
      const media = state.media || candidate.children.some(child => child.visible && mediaInFrame(frames, child.frame_id, child.document_id));
      if (state.identity && state.visible && !state.obstructed && media) return {frame, candidate, network};
    }
  }
  return null;
}

// Explain the existing verification gates without changing capture eligibility.
// These observations belong only to this visit and contain no request headers.
function verificationReason(job, frames) {
  if (target(job, frames)) return "The exact placement was observed, but capture did not complete within this page's inspection limits.";
  const associated = Array.from(frames.values()).filter(frame => matchingNetwork(job, frame));
  if (!associated.length) {
    const requested = Array.from(job.requests.values()).some(record =>
      matchingNetwork(job, {frame_id: record.frame_id, document_id: record.document_id}));
    return requested
      ? "The exact placement request completed, but its document could not be inspected in the final check."
      : "No completed successful ViewSense request for this exact Publisher ID and Slot ID was observed in an inspected document.";
  }
  const candidates = associated.flatMap(frame => frame.candidates
    .filter(candidate => candidate.state.identity).map(candidate => ({frame, candidate})));
  if (!candidates.length) return "The exact placement request completed, but no rendered element with its exact identity was verified.";
  if (!candidates.some(({frame}) => ancestorsVisible(frames, frame))) {
    return "The exact placement was identified, but its containing iframe was outside the viewport, obscured, or could not be verified.";
  }
  const visible = candidates.filter(({frame, candidate}) => ancestorsVisible(frames, frame) &&
    candidate.state.visible && !candidate.state.obstructed);
  if (!visible.length) return "The exact placement was identified, but its creative was outside the viewport or obscured at the final inspection.";
  return "The exact placement was identified, but loaded creative media could not be verified at the final inspection.";
}

async function scrollTarget(job, frames) {
  for (const frame of frames.values()) {
    const candidate = frame.candidates.find(candidate => candidate.state.identity);
    if (!candidate) continue;
    await inspectScript({target: {tabId: job.tabId, documentIds: [frame.document_id]}, world: "MAIN",
      func: (ids, index) => window.__viewSenseExtension.scroll(ids, index), args: [job.ids, candidate.index]});
    let current = frame;
    for (let depth = 0; current.frame_id !== 0 && depth < 8; depth++) {
      const parent = frames.get(current.parent);
      if (!parent) break;
      await inspectScript({target: {tabId: job.tabId, documentIds: [parent.document_id]}, world: "MAIN",
        func: child => window.__viewSenseExtension.scrollFrame(child), args: [current.frame_id]});
      current = parent;
    }
    return;
  }
  const root = frames.get(0) || (job.mainDocument && {document_id: job.mainDocument.documentId});
  if (!root) throw new Error("The publisher document could not be inspected.");
  return inspectScript({target: {tabId: job.tabId, documentIds: [root.document_id]}, world: "MAIN",
    func: () => {
      const before = scrollY;
      window.scrollBy({top: Math.round(innerHeight * 0.65), behavior: "instant"});
      return {before, after: scrollY};
    }});
}

async function capture(job, found) {
  const before = await bounded(chrome.tabs.get(job.tabId));
  const window = await bounded(chrome.windows.get(job.windowId));
  if (!before.active || !window.focused) throw new Error("Keep the publisher tab active for screenshot capture.");
  const generation = job.generation;
  let changed = false;
  const switched = info => { if (info.windowId === job.windowId && info.tabId !== job.tabId) changed = true; };
  chrome.tabs.onActivated.addListener(switched);
  let image;
  try { if (job.settings?.capture_screenshot !== false) image = await bounded(chrome.tabs.captureVisibleTab(job.windowId, {format: "png"}), 5000); }
  finally { chrome.tabs.onActivated.removeListener(switched); }
  const after = await bounded(chrome.tabs.get(job.tabId));
  const frames = await collect(job);
  const checked = target(job, frames);
  if (changed || !after.active || after.url !== before.url || generation !== job.generation || expired(job) ||
      !checked || checked.frame.document_id !== found.frame.document_id || checked.candidate.method !== found.candidate.method ||
      checked.candidate.state.signature !== found.candidate.state.signature ||
      JSON.stringify(checked.candidate.state.box) !== JSON.stringify(found.candidate.state.box)) {
    const error = new Error("The placement changed during capture; no screenshot was saved.");
    error.code = "TARGET_CHANGED";
    throw error;
  }
  const url = new URL(checked.network.url);
  url.search = new URLSearchParams({pub_id: job.ids.publisherId, slotid: job.ids.slotId}).toString();
  let recording;
  let recording_error;
  if (job.settings?.capture_recording) {
    try { recording = await requestRecording(job, checked); }
    catch { job.recordingFailure = job.recordingFailure || "setup"; recording_error = job.recordingFailure; }
    if (!image && !recording?.frames) throw new Error("No requested output was captured");
  }
  return {image, recording_frames: recording?.frames, recording_scroll_distance: recording?.scroll_distance_pixels, recording_error, final_url: after.url, evidence: {
    identity_match: true, rendered_element_verified: true, publisher_id: job.ids.publisherId, slot_id: job.ids.slotId,
    frame_id: checked.frame.frame_id, document_id: checked.frame.document_id, visit_id: job.visitId,
    association_method: checked.candidate.method, bounding_box: checked.candidate.state.box,
    network: {url: url.href, status: checked.network.status, frame_id: checked.frame.frame_id,
      document_id: checked.frame.document_id, visit_id: job.visitId}}};
}

// Kept separate from the existing screenshot/search implementation.
if (typeof importScripts === "function") importScripts("recording.js");

async function visit(job, url, stage) {
  await api(job, "/check-url", {url});
  const started = Date.now();
  const attempt = {url, page_type: stage, visit_id: crypto.randomUUID(), outcome: "not_found", reason: "No verified target observed.", duration_ms: 0};
  job.attempts.push(attempt);
  job.visitId = attempt.visit_id;
  job.requests.clear(); job.mainResponse = null; job.ready = false;
  job.mainDocument = null;
  job.frameDocuments = new Map();
  let discoveredLinks = [];
  try {
    await bounded(chrome.tabs.update(job.tabId, {url}), 5000);
    for (let i = 0; i < 60 && !expired(job); i++) {
      // Do not poll tabs.get here: on a busy publisher it can remain pending well
      // past this loop's intended deadline. DOM readiness arrives independently.
      if (job.ready) break;
      await delay(200);
    }
    await delay(1000);
    const current = job.mainDocument || await bounded(chrome.webNavigation.getFrame({tabId: job.tabId, frameId: 0}));
    if (!current?.url) throw new Error("The publisher document could not be inspected.");
    await api(job, "/check-url", {url: current.url});
    let frames = await collect(job);
    const root = frames.get(0);
    if (!root) {
      const error = new Error("The publisher document could not be inspected.");
      error.code = "DOCUMENT_INSPECTION_UNAVAILABLE";
      throw error;
    }
    const access = await api(job, "/access", {url: current.url, document: root.document,
      status: job.mainResponse?.status, challenge: job.mainResponse?.challenge});
    if (!access.allowed) {
      attempt.outcome = "blocked"; attempt.reason = access.reason;
      if (access.state === "access_denied") job.denials += 1;
      if (stage === "home" || access.state === "rate_limited" || job.denials >= 2) job.stop = true;
      return {blocked: true};
    }
    const [links] = await inspectScript({target: {tabId: job.tabId, documentIds: [root.document_id]}, world: "MAIN",
      func: () => window.__viewSenseExtension.links()});
    discoveredLinks = links?.result || [];
    let captureRetries = 0;
    for (let step = 0; step <= job.settings.max_scrolls && !expired(job); step++) {
      if (!frames.has(0)) {
        // A busy frame can time out once without losing links already discovered.
        frames = await collect(job);
      }
      const found = target(job, frames);
      if (found) {
        await delay(200);
        const fresh = target(job, await collect(job));
        if (fresh) {
          let screenshot;
          try { screenshot = await capture(job, fresh); }
          catch (error) {
            if (error.code !== "TARGET_CHANGED" || captureRetries >= 1) throw error;
            captureRetries += 1;
            frames = await collect(job);
            continue;
          }
          attempt.outcome = "found"; attempt.reason = "Exact placement verified and captured by the extension.";
          return {capture: {...screenshot, page_type: stage}};
        }
      }
      await scrollTarget(job, frames);
      await delay(700);
      frames = await collect(job);
    }
    attempt.reason = verificationReason(job, frames);
    return {links: discoveredLinks};
  } catch (error) {
    attempt.outcome = "incomplete";
    attempt.reason = job.recordingFailure
      ? `Automatic recording could not complete (${job.recordingFailure}). Keep the publisher tab active and enable the extension's debugger permission.`
      : error.code === "DOCUMENT_INSPECTION_UNAVAILABLE"
        ? "The publisher document could not be inspected; ad presence was not determined."
      : error.code === "BROWSER_OPERATION_TIMEOUT"
        ? "Chrome did not finish a page operation within its time limit; this page was not verified."
        : "Page inspection or capture could not complete. Keep the publisher tab active while the extension searches.";
    return {links: discoveredLinks};
  } finally { attempt.duration_ms = Date.now() - started; }
}

async function run(job) {
  job.settings = await api(job, "/start", {});
  job.ids = {publisherId: job.settings.publisher_id, slotId: job.settings.slot_id};
  job.deadline = Date.now() + job.settings.timeout_seconds * 1000;
  job.denials = 0; job.stop = false;
  // Resolve the app tab again: the user may have moved it since pressing the button.
  const appTab = await bounded(chrome.tabs.get(job.appTabId));
  const appWindow = await bounded(chrome.windows.get(appTab.windowId));
  if (appWindow.type !== "normal") throw new Error("Open Site Checks in a regular Chrome window.");
  job.windowId = appTab.windowId;
  const tab = await chrome.tabs.create({url: "about:blank", active: true,
    windowId: appTab.windowId, index: appTab.index + 1, openerTabId: job.appTabId});
  job.tabId = tab.id;
  if (tab.windowId !== appTab.windowId) {
    await chrome.tabs.remove(tab.id);
    throw new Error("The publisher tab could not open in the project's Chrome window.");
  }
  await rules(job, job.settings.homepage_url);
  let page = await visit(job, job.settings.homepage_url, "home");
  if (page.capture) return api(job, "/finish", {status: "found", ...page.capture, attempts: job.attempts});
  if (!job.stop && !expired(job)) {
    const plan = await api(job, "/plan", {links: page.links || []});
    for (const [stage, urls] of [["article", plan.articles], ["category", plan.categories]]) {
      for (const url of urls) {
        if (job.stop || expired(job)) break;
        page = await visit(job, url, stage);
        if (page.capture) return api(job, "/finish", {status: "found", ...page.capture, attempts: job.attempts});
      }
    }
  }
  const status = expired(job) ? "budget_exhausted" : job.stop ? "blocked" : job.attempts.some(a => a.outcome === "incomplete") ? "incomplete" : "not_found";
  await api(job, "/finish", {status, attempts: job.attempts});
}
