import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const directory = path.dirname(fileURLToPath(import.meta.url));

function environment() {
  const event = () => ({addListener(listener) { this.listener = listener; }, removeListener() {}});
  const chrome = {
    runtime: {onMessage: event()},
    webRequest: {onBeforeRequest: event(), onHeadersReceived: event(), onCompleted: event()},
    webNavigation: {onCommitted: event(), onDOMContentLoaded: event()},
    tabs: {onRemoved: event(), onActivated: event()}, windows: {}
  };
  const context = vm.createContext({chrome, URL, URLSearchParams, Date, Map, Set, Promise, setTimeout, clearTimeout,
    crypto: {randomUUID: () => "visit"}, AbortSignal});
  vm.runInContext(fs.readFileSync(path.join(directory, "../viewsense-capture/background.js"), "utf8"), context);
  const job = {tabId: 1, appTabId: 10, windowId: 2, generation: 0, cancelled: false, deadline: Date.now() + 60000,
    visitId: "visit", ids: {publisherId: "3", slotId: "213"}, requests: new Map()};
  const record = {completed: true, visit_id: "visit", frame_id: 7, document_id: "current", status: 200,
    url: "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=213"};
  job.requests.set("request", record);
  const state = {identity: true, visible: true, media: true, obstructed: false, signature: "stable",
    box: {x: 10, y: 10, width: 100, height: 80}};
  const root = {frame_id: 0, document_id: "root", parent: -1, candidates: [],
    frames: [{frame_id: 7, document_id: "current", visible: true}]};
  const child = {frame_id: 7, document_id: "current", parent: 0, frames: [],
    candidates: [{state, children: [], method: "viewsense_v5_slot_registry"}]};
  context.job = job;
  context.frames = new Map([[0, root], [7, child]]);
  return {context, chrome, job, record, child, root, state};
}

test("same-frame, document, visit and exact IDs are all required", () => {
  const {context, record, child} = environment();
  context.frame = child;
  assert.ok(vm.runInContext("matchingNetwork(job, frame)", context));
  for (const [key, value] of [["frame_id", 0], ["document_id", "old-homepage"], ["visit_id", "old-visit"],
    ["status", 403], ["challenge", true], ["url", "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=214"]]) {
    const previous = record[key];
    record[key] = value;
    assert.equal(vm.runInContext("matchingNetwork(job, frame)", context), undefined);
    record[key] = previous;
  }
});

test("committed documents are retained without waiting for tab status", () => {
  const {context, chrome, job} = environment();
  vm.runInContext("activeJob = job", context);
  chrome.webNavigation.onCommitted.listener({tabId: 1, frameId: 0, parentFrameId: -1,
    documentId: "new-root", url: "https://publisher.example/"});
  chrome.webNavigation.onCommitted.listener({tabId: 1, frameId: 7, parentFrameId: 0,
    documentId: "new-child", url: "https://publisher.example/frame"});
  assert.equal(job.mainDocument.documentId, "new-root");
  assert.equal(job.frameDocuments.get(7).documentId, "new-child");
  job.ready = false;
  chrome.webNavigation.onDOMContentLoaded.listener({tabId: 1, frameId: 0, documentId: "old-root"});
  assert.equal(job.ready, false);
  chrome.webNavigation.onDOMContentLoaded.listener({tabId: 1, frameId: 0, documentId: "new-root"});
  assert.equal(job.ready, true);
  chrome.webNavigation.onCommitted.listener({tabId: 1, frameId: 0, parentFrameId: -1,
    documentId: "article", url: "https://publisher.example/article"});
  assert.equal(job.frameDocuments.has(7), false);
});

test("a stalled child cannot prevent root inspection and injections run immediately", async () => {
  const {context, chrome, job} = environment();
  job.injected = new Set();
  job.frameDocuments = new Map([
    [0, {frameId: 0, parentFrameId: -1, documentId: "root"}],
    [7, {frameId: 7, parentFrameId: 0, documentId: "slow-child"}]
  ]);
  chrome.webNavigation.getAllFrames = () => {throw new Error("Do not query loading frames again");};
  chrome.scripting = {executeScript: options => {
    assert.equal(options.injectImmediately, true);
    const documentId = options.target.documentIds[0];
    if (documentId === "slow-child") return new Promise(() => {});
    return Promise.resolve([{documentId, result: {document: {}, candidates: [], frames: []}}]);
  }};
  const frames = await vm.runInContext("collect(job)", context);
  assert.ok(frames.has(0));
  assert.equal(frames.has(7), false);
});

test("browser operation waits have a real deadline", async () => {
  const {context} = environment();
  await assert.rejects(vm.runInContext("bounded(new Promise(() => {}), 10)", context), error => error.code === "BROWSER_OPERATION_TIMEOUT");
});

test("the exact network frame and its ancestors precede unrelated ad frames", async () => {
  const {context, chrome, job, record} = environment();
  job.injected = new Set();
  job.frameDocuments = new Map([[0, {frameId: 0, documentId: "root", parentFrameId: -1}]]);
  for (let id = 1; id <= 40; id++) job.frameDocuments.set(id, {frameId: id, documentId: `unrelated-${id}`, parentFrameId: 0});
  job.frameDocuments.set(99, {frameId: 99, documentId: "current", parentFrameId: 40});
  record.frame_id = 99;
  chrome.scripting = {executeScript: async options => {
    const documentId = options.target.documentIds[0];
    return [{documentId, result: {document: {}, candidates: [], frames: []}}];
  }};
  const frames = await vm.runInContext("collect(job)", context);
  assert.ok(frames.has(99));
  assert.ok(frames.has(40));
  assert.ok(frames.has(0));
  assert.equal(frames.size, 30);
});

test("page inspection starts from DOM readiness without polling tabs.get", async () => {
  const {context, chrome, job} = environment();
  job.settings = {max_scrolls: 0};
  job.attempts = [];
  chrome.tabs.get = () => {throw new Error("Tab status must not gate inspection");};
  chrome.tabs.update = async () => {
    job.ready = true;
    job.mainDocument = {url: "https://publisher.example/", documentId: "root"};
  };
  chrome.scripting = {executeScript: async options => {
    assert.equal(options.injectImmediately, true);
    assert.equal(options.target.documentIds[0], "root");
    return [{result: []}];
  }};
  vm.runInContext(`api = async (job,path) => path === '/access' ? {allowed:true} : {};
    collect = async () => frames; target = () => null; scrollTarget = async () => {};`, context);
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  assert.equal(job.attempts[0].outcome, "not_found");
});

test("a later inspection failure preserves discovered article and category links", async () => {
  const {context, chrome, job} = environment();
  job.settings = {max_scrolls: 1};
  job.attempts = [];
  chrome.tabs.update = async () => {
    job.ready = true;
    job.mainDocument = {url: "https://publisher.example/", documentId: "root"};
  };
  chrome.scripting = {executeScript: async () => [{result: [{url: "https://publisher.example/article"}]}]};
  vm.runInContext(`api = async (job,path) => path === '/access' ? {allowed:true} : {};
    let collections = 0, scrolls = 0;
    collect = async () => ++collections === 1 ? frames : new Map(); target = () => null;
    scrollTarget = async () => {if (++scrolls > 1) throw new Error('Busy document');};`, context);
  const result = await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  assert.equal(job.attempts[0].outcome, "incomplete");
  assert.equal(result.links[0].url, "https://publisher.example/article");
});

test("unrelated resources cannot fill the ad observation budget", () => {
  const {context, chrome, job} = environment();
  vm.runInContext("activeJob = job", context);
  for (let index = 0; index < 500; index++) {
    chrome.webRequest.onBeforeRequest.listener({tabId: 1, type: "image", requestId: String(index),
      url: "https://publisher.example/photo.png"});
  }
  chrome.webRequest.onBeforeRequest.listener({tabId: 1, type: "xmlhttprequest", requestId: "target",
    frameId: 7, documentId: "current", url: "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=213"});
  assert.ok(job.requests.has("target"));
  assert.equal(job.requests.size, 2);
});

test("an unrelated visible banner or hidden ancestor cannot verify an ad", () => {
  const {context, state, root} = environment();
  assert.ok(vm.runInContext("target(job, frames)", context));
  for (const [key, value] of [["identity", false], ["media", false], ["visible", false], ["obstructed", true]]) {
    const previous = state[key]; state[key] = value;
    assert.equal(vm.runInContext("target(job, frames)", context), null);
    state[key] = previous;
  }
  root.frames[0].visible = false;
  assert.equal(vm.runInContext("target(job, frames)", context), null);
});

test("inactive owned tab is never captured", async () => {
  const {context, chrome} = environment();
  chrome.tabs.get = async () => ({active: false});
  chrome.windows.get = async () => ({focused: true});
  let captures = 0;
  chrome.tabs.captureVisibleTab = async () => { captures++; };
  await assert.rejects(vm.runInContext("capture(job, target(job, frames))", context));
  assert.equal(captures, 0);
});

test("a tab switch during capture is rejected even if the user switches back", async () => {
  const {context, chrome} = environment();
  chrome.tabs.get = async () => ({active: true, url: "https://publisher.example/"});
  chrome.windows.get = async () => ({focused: true});
  let activated;
  chrome.tabs.onActivated.addListener = listener => { activated = listener; };
  chrome.tabs.captureVisibleTab = async () => { activated({windowId: 2, tabId: 99}); return "image"; };
  vm.runInContext("collect = async () => frames", context);
  await assert.rejects(vm.runInContext("capture(job, target(job, frames))", context));
});

test("navigation during capture invalidates its evidence", async () => {
  const {context, chrome, job} = environment();
  chrome.tabs.get = async () => ({active: true, url: "https://publisher.example/"});
  chrome.windows.get = async () => ({focused: true});
  chrome.tabs.captureVisibleTab = async () => { job.generation++; return "image"; };
  vm.runInContext("collect = async () => frames", context);
  await assert.rejects(vm.runInContext("capture(job, target(job, frames))", context));
});

test("homepage, articles, categories stay ordered", async () => {
  const {context, chrome, job} = environment();
  const visited = [];
  context.visited = visited;
  job.attempts = [];
  chrome.tabs.get = async () => ({windowId: 2, index: 0});
  chrome.windows.get = async () => ({type: "normal"});
  chrome.tabs.create = async () => ({id: 1, windowId: 2});
  vm.runInContext(`
    rules = async () => {};
    api = async (job, path) => path === '/start' ? {publisher_id:'3',slot_id:'213',homepage_url:'https://publisher.example/',timeout_seconds:180}
      : path === '/plan' ? {articles:['https://publisher.example/a1','https://publisher.example/a2'],categories:['https://publisher.example/section']} : {};
    visit = async (job,url,stage) => {visited.push(stage);return stage === 'category' ? {capture:{image:'fixture'}} : {links:[]};};
  `, context);
  await vm.runInContext("run(job)", context);
  assert.deepEqual(visited, ["home", "article", "article", "category"]);
});

test("publisher restriction stops further stages", async () => {
  const {context, chrome, job} = environment();
  const visited = [];
  context.visited = visited;
  job.attempts = [];
  chrome.tabs.get = async () => ({windowId: 2, index: 0});
  chrome.windows.get = async () => ({type: "normal"});
  chrome.tabs.create = async () => ({id: 1, windowId: 2});
  vm.runInContext(`
    rules = async () => {};
    api = async (job, path) => path === '/start' ? {publisher_id:'3',slot_id:'213',homepage_url:'https://publisher.example/',timeout_seconds:180}
      : path === '/plan' ? {articles:['https://publisher.example/a1','https://publisher.example/a2'],categories:['https://publisher.example/section']} : {};
    visit = async (job,url,stage) => {visited.push(stage);if (stage === 'article') job.stop=true;return {links:[]};};
  `, context);
  await vm.runInContext("run(job)", context);
  assert.deepEqual(visited, ["home", "article"]);
});

test("only the local Sites screen can request an extension search", () => {
  const {context} = environment();
  for (const url of ["https://publisher.example/", "http://localhost:3000/", "http://localhost:9999/sites"]) {
    context.sender = {tab: {id: 1}, url};
    assert.equal(vm.runInContext("allowedSender(sender)", context), false);
  }
  context.sender = {tab: {id: 1}, url: "http://localhost:3000/sites"};
  assert.equal(vm.runInContext("allowedSender(sender)", context), true);
});

test("publisher opens beside the app tab in its current window after a tab move", async () => {
  const {context, chrome, job} = environment();
  let options;
  chrome.tabs.get = async () => ({windowId: 7, index: 3});
  chrome.windows.get = async () => ({type: "normal"});
  chrome.tabs.create = async value => { options = value; return {id: 1, windowId: value.windowId}; };
  vm.runInContext(`
    rules = async () => {};
    api = async () => ({publisher_id:'3',slot_id:'213',homepage_url:'https://publisher.example/',timeout_seconds:180});
    visit = async () => ({capture:{image:'fixture'}});
  `, context);
  await vm.runInContext("run(job)", context);
  assert.equal(options.windowId, 7);
  assert.equal(options.index, 4);
  assert.equal(options.openerTabId, 10);
  assert.equal(job.windowId, 7);
});

test("extension does not create a publisher tab from a popup or app window", async () => {
  const {context, chrome} = environment();
  let created = false;
  chrome.tabs.get = async () => ({windowId: 2, index: 0});
  chrome.windows.get = async () => ({type: "popup"});
  chrome.tabs.create = async () => { created = true; };
  vm.runInContext("api = async () => ({publisher_id:'3',slot_id:'213',timeout_seconds:180})", context);
  await assert.rejects(vm.runInContext("run(job)", context));
  assert.equal(created, false);
});

function automaticRecorder(waitForMotion = false) {
  const env = environment();
  const {context, chrome} = env;
  let clock = 0;
  const commands = [];
  const event = () => ({addListener(listener) {this.listener = listener;}, removeListener() {this.removed = true;}});
  chrome.debugger = {
    onEvent: event(), onDetach: event(),
    attach: async source => { commands.push(["attach", source.tabId]); },
    detach: async source => { commands.push(["detach", source.tabId]); },
    sendCommand: async (source, method) => {
      commands.push([method, source.tabId]);
      if (method === "Page.startScreencast" && !waitForMotion) {
        chrome.debugger.onEvent.listener({tabId: 99}, "Page.screencastFrame", {sessionId: 99, data: "unrelated"});
        chrome.debugger.onEvent.listener(source, "Page.screencastFrame", {sessionId: 1, data: "fixture-jpeg"});
      }
    }
  };
  context.performance = {now: () => clock};
  context.clearTimeout = clearTimeout;
  context.advanceClock = () => {clock = 8400;};
  context.startMotion = () => {
    if (waitForMotion) chrome.debugger.onEvent.listener({tabId: 1}, "Page.screencastFrame", {sessionId: 1, data: "fixture-jpeg"});
  };
  vm.runInContext(fs.readFileSync(path.join(directory, "../viewsense-capture/recording.js"), "utf8"), context);
  vm.runInContext(`activeJob = job; collect = async () => frames; api = async () => ({});
    scrollRecording = async () => {startMotion(); advanceClock(); return 70;};`, context);
  return {...env, commands};
}

test("recording starts automatically on only the owned tab and cleans up", async () => {
  const {context, chrome, commands, job} = automaticRecorder();
  const result = await vm.runInContext("requestRecording(job, target(job, frames))", context);
  assert.equal(result.frames.duration_ms, 8400);
  assert.equal(result.frames.frames.length, 1);
  assert.equal(result.frames.frames[0].data, "fixture-jpeg");
  assert.equal(result.scroll_distance_pixels, 70);
  assert.equal(commands.filter(([method]) => method === "Page.screencastFrameAck").length, 1);
  assert.ok(commands.every(([, tab]) => tab === 1));
  assert.deepEqual(commands.at(-1), ["detach", 1]);
  assert.equal(chrome.debugger.onEvent.removed, true);
  assert.equal(chrome.debugger.onDetach.removed, true);
  assert.equal(job.recordingActive, false);
});

test("the app tab cannot be attached for recording", async () => {
  const {context, commands, job} = automaticRecorder();
  job.tabId = job.appTabId;
  await assert.rejects(vm.runInContext("requestRecording(job, {})", context), /No owned publisher tab/);
  assert.equal(commands.length, 0);
});

test("a static tab can emit its first frame after scrolling starts", async () => {
  const {context} = automaticRecorder(true);
  const result = await vm.runInContext("requestRecording(job, target(job, frames))", context);
  assert.equal(result.frames.frames.length, 1);
  assert.equal(result.frames.frames[0].at_ms, 0);
});

test("user detachment invalidates the recording and releases listeners", async () => {
  const {context, chrome, commands} = automaticRecorder();
  context.detachNow = () => chrome.debugger.onDetach.listener({tabId: 1});
  vm.runInContext("scrollRecording = async () => {advanceClock(); detachNow(); return 70;}", context);
  await assert.rejects(vm.runInContext("requestRecording(job, target(job, frames))", context), /interrupted/);
  assert.deepEqual(commands.at(-1), ["detach", 1]);
  assert.equal(chrome.debugger.onEvent.removed, true);
});

test("a changed target is rejected before frame recording starts", async () => {
  const {context, commands} = automaticRecorder();
  vm.runInContext("collect = async () => new Map(); scrollTarget = async () => {}", context);
  await assert.rejects(vm.runInContext("requestRecording(job, {})", context), /target changed/);
  assert.deepEqual(commands, [["attach", 1], ["detach", 1]]);
});

test("failed verification reports the distinct gate without accepting unverified ads", () => {
  const {context, job, record, child, root, state} = environment();
  const reason = () => vm.runInContext("verificationReason(job, frames)", context);
  assert.match(reason(), /capture did not complete/);
  record.status = 403;
  assert.match(reason(), /No completed successful/);
  record.status = 200;
  context.frames.delete(7);
  assert.match(reason(), /document could not be inspected/);
  context.frames.set(7, child);
  state.identity = false;
  assert.match(reason(), /no rendered element/);
  state.identity = true;
  root.frames[0].visible = false;
  assert.match(reason(), /containing iframe/);
  root.frames[0].visible = true;
  state.visible = false;
  assert.match(reason(), /outside the viewport or obscured/);
  state.visible = true;
  state.media = false;
  assert.match(reason(), /loaded creative media/);
  assert.equal(vm.runInContext("target(job, frames)", context), null);
  state.media = true;
  record.visit_id = "previous-homepage";
  assert.match(reason(), /No completed successful/);
});

function twoPairs() {
  const env = environment();
  const {context, job, child} = env;
  const A = {index: 0, publisherId: "3", slotId: "213"};
  const B = {index: 1, publisherId: "3", slotId: "214"};
  job.targets = [A, B];
  job.pending = new Set([0, 1]);
  const candidate = (ids, overrides = {}) => ({ids: {publisherId: ids.publisherId, slotId: ids.slotId}, index: 0,
    method: "viewsense_v5_slot_registry", children: [], state: {identity: true, visible: true, media: true,
      obstructed: false, signature: "stable-" + ids.slotId, box: {x: 10, y: 10, width: 100, height: 80}, ...overrides}});
  child.candidates = [candidate(A), candidate(B)];
  context.A = A; context.B = B;
  return {...env, A, B, candidate};
}

test("per-pair target ignores the other pair's request", () => {
  const {context, child} = twoPairs();
  const a = vm.runInContext("target(job, frames, A)", context);
  assert.equal(a.candidate, child.candidates[0]);
  assert.equal(a.ids.slotId, "213");
  assert.equal(vm.runInContext("target(job, frames, B)", context), null);
  assert.equal(vm.runInContext("matchingNetwork(job, frames.get(7), B)", context), undefined);
  // An unpaired call keeps using job.ids (target 0).
  assert.ok(vm.runInContext("target(job, frames)", context));
});

function multiVisit(foundFailures = 0) {
  const env = twoPairs();
  const {context, chrome, job, child, A, B, candidate} = env;
  job.settings = {max_scrolls: 2};
  job.attempts = [];
  const recordA = job.requests.get("request");
  const recordB = {completed: true, visit_id: "visit", frame_id: 7, document_id: "current", status: 200,
    url: "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=214"};
  chrome.tabs.update = async () => {
    // visit() clears the previous page's records before navigating.
    job.requests.set("request", recordA);
    job.requests.set("request-b", recordB);
    job.ready = true;
    job.mainDocument = {url: "https://publisher.example/", documentId: "root"};
  };
  chrome.scripting = {executeScript: async () => [{result: []}]};
  const calls = [];
  context.calls = calls;
  context.phase = 0;
  context.failures = foundFailures;
  // Step 0 shows only pair A verified; after the page scroll only pair B is verified.
  context.pageA = [candidate(A), candidate(B, {media: false})];
  context.pageB = [candidate(A, {identity: false}), candidate(B)];
  context.child = child;
  vm.runInContext(`
    api = async (job, path, body) => {
      calls.push({path, body});
      if (path === '/access') return {allowed: true};
      if (path === '/found' && body.target_index === 0 && failures > 0) { failures--; throw new Error('timeout'); }
      return {saved: true};
    };
    collect = async () => { child.candidates = phase === 0 ? pageA : pageB; return frames; };
    capture = async (job, found, ids) => ({image: 'fixture', final_url: 'https://publisher.example/',
      evidence: {publisher_id: ids.publisherId, slot_id: ids.slotId}});
    scrollTarget = async () => { phase = 1; };
  `, context);
  return {...env, calls};
}

test("visit sends /found for pair A and keeps searching for pair B", async () => {
  const {context, job, calls} = multiVisit();
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  const found = calls.filter(call => call.path === "/found");
  assert.deepEqual(found.map(call => call.body.target_index), [0, 1]);
  assert.equal(found[0].body.evidence.slot_id, "213");
  assert.equal(found[1].body.evidence.slot_id, "214");
  assert.equal(found[0].body.page_type, "home");
  assert.equal(job.pending.size, 0);
  assert.equal(job.attempts[0].outcome, "found");
  assert.equal(job.attempts[0].targets["3/213"].outcome, "found");
  assert.equal(job.attempts[0].targets["3/214"].outcome, "found");
  assert.equal(calls.some(call => call.path === "/finish"), false);
});

test("a failed pair stays pending for later pages", async () => {
  const {context, job, calls} = multiVisit(1);
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  const found = calls.filter(call => call.path === "/found");
  assert.deepEqual(found.map(call => call.body.target_index), [0, 1]);
  assert.ok(job.pending.has(0));
  assert.equal(job.pending.has(1), false);
  assert.equal(job.attempts[0].targets["3/213"].outcome, "incomplete");
  assert.equal(job.attempts[0].outcome, "found");
});

test("an already stored pair is dropped from pending", async () => {
  const {context, job} = multiVisit();
  vm.runInContext(`const previous = api; api = async (job, path, body) => {
    if (path === '/found' && body.target_index === 0) { calls.push({path, body}); const error = new Error('used'); error.code = 'EXTENSION_JOB_USED'; throw error; }
    return previous(job, path, body);
  };`, context);
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  assert.equal(job.pending.size, 0);
});

test("ping reports multi_target and version 1.4.0", () => {
  const {chrome} = environment();
  const manifest = JSON.parse(fs.readFileSync(path.join(directory, "../viewsense-capture/manifest.json"), "utf8"));
  chrome.runtime.getManifest = () => manifest;
  let response;
  chrome.runtime.onMessage.listener({action: "ping"}, {tab: {id: 1}, url: "http://localhost:3000/sites"}, value => { response = value; });
  assert.equal(response.version, "1.4.0");
  assert.equal(response.multi_target, true);
});

test("the request record cap scales with the number of placements", () => {
  const {context, chrome, job} = environment();
  job.targets = [{index: 0}, {index: 1}, {index: 2}];
  vm.runInContext("activeJob = job", context);
  job.requests.clear();
  for (let index = 0; index < 300; index++) {
    chrome.webRequest.onBeforeRequest.listener({tabId: 1, type: "xmlhttprequest", requestId: String(index),
      frameId: 7, documentId: "current", url: "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=213"});
  }
  assert.equal(job.requests.size, 240);
});

test("single-target run stores through /found then closes with /finish", async () => {
  const {context, chrome, job} = environment();
  job.attempts = [];
  chrome.tabs.get = async () => ({windowId: 2, index: 0});
  chrome.windows.get = async () => ({type: "normal"});
  chrome.tabs.create = async () => ({id: 1, windowId: 2});
  const paths = [];
  context.paths = paths;
  vm.runInContext(`
    rules = async () => {};
    api = async (job, path, body) => { paths.push(path); return path === '/start'
      ? {publisher_id:'3',slot_id:'213',targets:[{index:0,publisher_id:'3',slot_id:'213'}],homepage_url:'https://publisher.example/',
         timeout_seconds:180,capture_extension_seconds:45,ceiling_seconds:330} : {}; };
    visit = async (job) => { job.pending.delete(0); return {links:[]}; };
  `, context);
  await vm.runInContext("run(job)", context);
  assert.deepEqual(paths, ["/start", "/finish"]);
});

test("page scroll rotates among pending identities and resumes from the scan cursor", async () => {
  const {context, chrome} = twoPairs();
  const scripts = [];
  chrome.scripting = {executeScript: async options => { scripts.push(options); return [{result: {before: 0, after: 900}}]; }};
  await vm.runInContext("scrollTarget(job, frames, [A, B], {step: 0})", context);
  assert.equal(scripts[0].args[0].slotId, "213");
  scripts.length = 0;
  await vm.runInContext("scrollTarget(job, frames, [A, B], {step: 1})", context);
  assert.equal(scripts[0].args[0].slotId, "214");
  assert.equal("index" in scripts[0].args[0], false);
  scripts.length = 0;
  const moved = await vm.runInContext("scrollTarget(job, new Map([[0, frames.get(0)]]), [A, B], {cursor: 600, step: 0})", context);
  assert.equal(scripts.length, 1);
  assert.equal(scripts[0].args[0], 600);
  assert.equal(moved[0].result.after, 900);
});

test("the /found body reports the capturing page as found", async () => {
  const {context, calls} = multiVisit();
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  const [first, second] = calls.filter(call => call.path === "/found");
  const page = first.body.attempts.at(-1);
  assert.equal(page.outcome, "found");
  assert.equal(page.targets["3/213"].outcome, "found");
  assert.equal(page.targets["3/213"].reason, "Exact placement verified and captured by the extension.");
  assert.equal(page.targets["3/214"].outcome, "not_found");
  assert.ok(page.duration_ms > 0);
  assert.equal(second.body.attempts.at(-1).reason, "Captured 2 of 2 placements searched on this page.");
});

test("a slot that never verifies stops pinning the scroll so a lower slot is found", async () => {
  const {context, chrome, job, child, A, B, candidate} = twoPairs();
  job.settings = {max_scrolls: 5};
  job.attempts = [];
  const recordA = job.requests.get("request");
  const recordB = {completed: true, visit_id: "visit", frame_id: 7, document_id: "current", status: 200,
    url: "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=214"};
  chrome.tabs.update = async () => {
    job.requests.set("request", recordA);
    job.ready = true;
    job.mainDocument = {url: "https://publisher.example/", documentId: "root"};
  };
  let pageScrolls = 0;
  const candidateScrolls = [];
  chrome.scripting = {executeScript: async options => {
    const source = String(options.func);
    if (source.includes("scrollBy")) {
      // B's slot lazy-loads only once the page itself has been scrolled.
      pageScrolls++;
      job.requests.set("request-b", recordB);
      return [{result: {before: 0, after: 700}}];
    }
    if (source.includes(".scroll(")) candidateScrolls.push(options.args[0].slotId);
    return [{result: []}];
  }};
  const stuck = candidate(A, {media: false});
  context.pageAOnly = [stuck];
  context.pageBoth = [stuck, candidate(B)];
  context.child = child;
  context.calls = [];
  context.scrolled = () => pageScrolls > 0;
  vm.runInContext(`
    api = async (job, path, body) => { calls.push({path, body}); return path === '/access' ? {allowed: true} : {saved: true}; };
    collect = async () => { child.candidates = scrolled() ? pageBoth : pageAOnly; return frames; };
    capture = async (job, found, ids) => ({image: 'fixture', evidence: {publisher_id: ids.publisherId, slot_id: ids.slotId}});
  `, context);
  await vm.runInContext("visit(job, 'https://publisher.example/', 'home')", context);
  assert.deepEqual([...candidateScrolls], ["213", "213"]);
  assert.ok(pageScrolls >= 1);
  const found = context.calls.filter(call => call.path === "/found");
  assert.deepEqual(found.map(call => call.body.target_index), [1]);
  assert.ok(job.pending.has(0));
  assert.equal(job.pending.has(1), false);
});
