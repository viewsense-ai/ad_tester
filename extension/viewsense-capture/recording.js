/* global chrome, activeJob, api, collect, target, scrollTarget, delay, expired */
/* exported requestRecording */

async function scrollRecording(job, found) {
  const frames = await collect(job);
  let frame = found.frame;
  let box = {...found.candidate.state.box};
  for (let depth = 0; frame.frame_id !== 0 && depth < 8; depth++) {
    const parent = frames.get(frame.parent);
    const owner = parent?.frames.find(child => child.frame_id === frame.frame_id && child.document_id === frame.document_id)?.box;
    if (!owner) throw new Error("The recording frame could not be verified");
    const top = Math.min(box.y + owner.y, owner.y);
    const bottom = Math.max(box.y + owner.y + box.height, owner.y + owner.height);
    box = {...box, x: box.x + owner.x, y: top, height: bottom - top};
    frame = parent;
  }
  let changed = false;
  const switched = info => { if (info.windowId === job.windowId && info.tabId !== job.tabId) changed = true; };
  const focused = id => { if (id !== job.windowId) changed = true; };
  const generation = job.generation;
  chrome.tabs.onActivated.addListener(switched);
  chrome.windows.onFocusChanged.addListener(focused);
  try {
    const motion = chrome.scripting.executeScript({target: {tabId: job.tabId}, world: "MAIN", func: async box => {
      const original = {x: scrollX, y: scrollY};
      const max = Math.max(0, document.documentElement.scrollHeight - innerHeight);
      const down = Math.max(0, Math.min(70, max - scrollY, box.y - 24));
      const up = Math.max(0, Math.min(70, scrollY, innerHeight - box.y - box.height - 24));
      const distance = down >= 8 ? down : -up;
      const started = performance.now();
      try {
        await new Promise(resolve => {
          function frame(now) {
            const seconds = (now - started) / 1000;
            let amount = 0;
            if (seconds >= 1 && seconds < 4) amount = (1 - Math.cos(Math.PI * (seconds - 1) / 3)) / 2;
            if (seconds >= 4 && seconds < 7) amount = (1 + Math.cos(Math.PI * (seconds - 4) / 3)) / 2;
            scrollTo({left: original.x, top: original.y + distance * amount, behavior: "instant"});
            if (seconds < 8.1) requestAnimationFrame(frame); else resolve();
          }
          requestAnimationFrame(frame);
        });
      } finally { scrollTo({left: original.x, top: original.y, behavior: "instant"}); }
      return distance;
    }, args: [box]});
    let complete = false;
    let failure;
    motion.then(() => { complete = true; }, error => { failure = error; complete = true; });
    while (!complete) {
      await delay(250);
      const tab = await chrome.tabs.get(job.tabId);
      const checked = target(job, await collect(job), found.ids);
      if (changed || !tab.active || generation !== job.generation || expired(job) || !checked ||
          checked.frame.document_id !== found.frame.document_id || checked.frame.frame_id !== found.frame.frame_id ||
          checked.candidate.state.signature !== found.candidate.state.signature) changed = true;
    }
    if (failure || changed) throw new Error("The target changed during recording");
    const result = await motion;
    return result[0]?.result || 0;
  } finally {
    chrome.tabs.onActivated.removeListener(switched);
    chrome.windows.onFocusChanged.removeListener(focused);
  }
}

globalThis.requestRecording = async function(job, found) {
  if (activeJob !== job || job.tabId === job.appTabId || expired(job)) throw new Error("No owned publisher tab");
  if (Date.now() + 15000 >= job.deadline) throw new Error("Not enough capture time remains");
  const source = {tabId: job.tabId};
  const frames = [];
  let attached = false;
  let streaming = false;
  let detached = false;
  let overflow = false;
  let bytes = 0;
  let firstTime;
  let lastTime = -1000;
  let firstFrame;
  const ready = new Promise(resolve => { firstFrame = resolve; });
  const frameEvent = (sender, method, params) => {
    if (sender.tabId !== job.tabId || sender.sessionId || method !== "Page.screencastFrame") return;
    chrome.debugger.sendCommand(source, "Page.screencastFrameAck", {sessionId: params.sessionId}).catch(() => { detached = true; });
    if (typeof params.data !== "string" || overflow) return;
    const now = performance.now();
    if (firstTime === undefined) firstTime = now;
    const elapsed = now - firstTime;
    if (elapsed > 8400 || now - lastTime < 1000 / 15) return;
    bytes += Math.ceil(params.data.length * 3 / 4);
    if (frames.length >= 150 || params.data.length > 1000000 || bytes > 12000000) { overflow = true; return; }
    frames.push({at_ms: frames.length ? Math.round(elapsed) : 0, data: params.data});
    lastTime = now;
    firstFrame();
  };
  const ended = sender => { if (attached && sender.tabId === job.tabId) detached = true; };
  chrome.debugger.onEvent.addListener(frameEvent);
  chrome.debugger.onDetach.addListener(ended);
  let stage = "attach";
  let readinessTimer;
  let motion;
  try {
    // Only this search's created publisher tab is attached. No personal/app tabs,
    // remote debugging port, permission bypass, or network commands are used.
    await chrome.debugger.attach(source, "1.3");
    attached = true;
    stage = "target_verification";
    let observed = await collect(job);
    let fresh = target(job, observed, found.ids);
    if (!fresh) {
      await scrollTarget(job, observed, found.ids ? [found.ids] : undefined);
      observed = await collect(job);
      fresh = target(job, observed, found.ids);
    }
    if (!fresh || fresh.frame.document_id !== found.frame.document_id || fresh.frame.frame_id !== found.frame.frame_id ||
        fresh.candidate.state.signature !== found.candidate.state.signature) throw new Error("The target changed before recording");
    stage = "recorder_start";
    await api(job, "/progress", {stage: "recording"});
    await chrome.debugger.sendCommand(source, "Page.startScreencast", {
      format: "jpeg", quality: 65, maxWidth: 1280, maxHeight: 800, everyNthFrame: 1
    });
    streaming = true;
    job.recordingActive = true;
    // A static tab may emit its first frame only when pixels change. Start the
    // verified scroll while waiting, rather than waiting for frames to scroll.
    motion = scrollRecording(job, fresh);
    motion.catch(() => {});
    await Promise.race([ready, new Promise((resolve, reject) => {
      readinessTimer = setTimeout(() => { stage = "frames_timeout"; reject(new Error("No tab frames arrived")); }, 5000);
    })]);
    clearTimeout(readinessTimer);
    stage = "target_verification";
    const distance = await motion;
    await delay(Math.max(0, 8400 - (performance.now() - firstTime)));
    if (overflow || detached || expired(job)) throw new Error("The tab recording was interrupted");
    await chrome.debugger.sendCommand(source, "Page.stopScreencast");
    streaming = false;
    if (detached || !frames.length) throw new Error("The tab recording ended without frames");
    return {frames: {duration_ms: 8400, frames}, scroll_distance_pixels: distance};
  } catch (error) {
    job.recordingFailure = stage;
    throw error;
  } finally {
    if (motion) await motion.catch(() => {});
    job.recordingActive = false;
    clearTimeout(readinessTimer);
    if (attached) {
      if (streaming) await chrome.debugger.sendCommand(source, "Page.stopScreencast").catch(() => {});
      attached = false;
      await chrome.debugger.detach(source).catch(() => {});
    }
    chrome.debugger.onEvent.removeListener(frameEvent);
    chrome.debugger.onDetach.removeListener(ended);
  }
};
