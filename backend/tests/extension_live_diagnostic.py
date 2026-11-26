"""Owned-profile diagnostic: attach only to the extension worker, not publisher tabs."""
import argparse
import asyncio
import base64
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile

import httpx
import uvicorn
import websockets

from app.config import Settings
from app.main import create_app
from app.services.chrome_search_session import browser_endpoint, installed_chrome


async def main(url, publisher, slot, extension_source=None):
    root = Path(__file__).resolve().parents[2]
    work = Path(tempfile.mkdtemp(prefix="extension-live-", dir=root / ".data/diagnostics"))
    extension = work / "extension"
    shutil.copytree(Path(extension_source) if extension_source else root / "extension/viewsense-capture", extension)
    inspector = extension / "inspector.bundle.js"
    inspector_source = inspector.read_text(encoding="utf-8")
    inspector_source = inspector_source.replace("document: sharedDocument(), media_loaded:", """sdk_diagnostic: {
      version: window.AdServe?.version,
      publisher: window.AdServe?._state?.config?.publisherId,
      tags: Array.from(document.querySelectorAll('script[data-pub-id]')).slice(0,30).map(t=>({publisher:t.getAttribute('data-pub-id'),slot:t.getAttribute('data-slotid'),rendered:t.getAttribute('data-adserve-rendered')})),
      slots: window.AdServe?._state?.slots instanceof Map ? Array.from(window.AdServe._state.slots.values()).slice(0,30).map(s=>({slot:s.slotId,loaded:s.loaded,request:!!s.requestUid,error:!!s.error,connected:!!s.container?.isConnected})) : []
    }, document: sharedDocument(), media_loaded:""")
    inspector.write_text(inspector_source, encoding="utf-8")
    background = extension / "background.js"
    source = background.read_text().replace("127.0.0.1:8000", "127.0.0.1:8002")
    source = source.replace('await bounded(chrome.tabs.update(job.tabId, {url}), 5000);', 'job.diagnosticPhase="navigate"; await bounded(chrome.tabs.update(job.tabId, {url}), 5000);')
    source = source.replace('const current = job.mainDocument', 'job.diagnosticPhase="document"; const current = job.mainDocument')
    source = source.replace('await api(job, "/check-url", {url: current.url});', 'job.diagnosticPhase="validate"; await api(job, "/check-url", {url: current.url});')
    source = source.replace('let frames = await collect(job);', 'job.diagnosticPhase="inspect"; let frames = await collect(job);')
    source = source.replace('attempt.outcome = "incomplete";', 'job.inspectionError={code:error.code,type:error.name,line:String(error.stack).match(/background.js:\\d+:\\d+/)?.[0]}; attempt.outcome = "incomplete";')
    background.write_text(source + '''
const diagnosticScroll = scrollTarget;
scrollTarget = async (job,frames) => {
  const result=await diagnosticScroll(job,frames);job.lastScroll=result?.[0]?.result;
};
const diagnosticReadFrame = readFrame;
readFrame = async (job, frame) => {
  const observed = await diagnosticReadFrame(job, frame);
  job.detection = job.detection || {};
  if (observed) job.detection[frame.frameId] = {frame:frame.frameId,sdk:observed.sdk_diagnostic,candidates:observed.candidates.map(c=>({method:c.method,identity:c.state.identity,visible:c.state.visible,media:c.state.media,obstructed:c.state.obstructed,children:c.children.map(f=>({frame:f.frame_id,visible:f.visible}))})),frames:observed.frames.map(f=>({frame:f.frame_id,visible:f.visible})),media:observed.media_loaded};
  return observed;
};
const diagnosticCapture = capture;
capture = async (job, found) => {
  job.captureAttempted = true;
  try { return await diagnosticCapture(job,found); }
  catch(error) { job.captureFailure={type:error.name,code:error.code,focus:error.message==='Keep the publisher tab active for screenshot capture.',line:String(error.stack).match(/background.js:\\d+:\\d+/)?.[0]};throw error; }
};
''')
    server = uvicorn.Server(uvicorn.Config(create_app(Settings()), host="127.0.0.1", port=8002, log_level="error", access_log=False))
    task = asyncio.create_task(server.serve())
    process = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(.1)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([str(installed_chrome()), f"--user-data-dir={work / 'profile'}",
            f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1", "--enable-unsafe-extension-debugging",
            "--no-first-run", "--no-default-browser-check", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                endpoint = await asyncio.to_thread(browser_endpoint, port)
                break
            except OSError:
                await asyncio.sleep(.2)
        async with websockets.connect(endpoint, max_size=12_000_000) as connection, httpx.AsyncClient(timeout=20) as client:
            sequence = 0

            async def command(method, params=None, session=None):
                nonlocal sequence
                sequence += 1
                message = {"id": sequence, "method": method, "params": params or {}}
                if session:
                    message["sessionId"] = session
                await connection.send(json.dumps(message))
                while True:
                    answer = json.loads(await asyncio.wait_for(connection.recv(), 12))
                    if answer.get("id") == sequence:
                        if "error" in answer:
                            raise RuntimeError("Diagnostic browser command failed")
                        return answer.get("result", {})

            loaded = await command("Extensions.loadUnpacked", {"path": str(extension)})
            for _ in range(50):
                targets = (await command("Target.getTargets"))["targetInfos"]
                worker = next((t for t in targets if t["url"] == f"chrome-extension://{loaded['id']}/background.js"), None)
                if worker:
                    break
                await asyncio.sleep(.2)
            session = (await command("Target.attachToTarget", {"targetId": worker["targetId"], "flatten": True}))["sessionId"]

            async def evaluate(expression):
                value = await command("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True}, session)
                if value.get("exceptionDetails"):
                    raise RuntimeError("Diagnostic extension evaluation failed")
                return value["result"].get("value")

            response = await client.post("http://127.0.0.1:8002/api/extension-searches", json={"url": url, "publisher_id": publisher, "slot_id": slot})
            response.raise_for_status()
            ticket = response.json()
            # Start the existing runner with a real backend ticket in this owned
            # profile. No publisher CDP attachment or request interception.
            await evaluate('''(async()=>{const tab=await chrome.tabs.create({url:'http://localhost:3000/sites'});
              const job={...''' + json.dumps(ticket) + ''',appTabId:tab.id,windowId:tab.windowId,requests:new Map(),injected:new Set(),generation:0,attempts:[],cancelled:false};
              activeJob=job;run(job).catch(async()=>{await api(job,'/finish',{status:'incomplete',attempts:job.attempts});});return true;})()''')
            print("Started existing extension runner; publisher is not attached to CDP.", flush=True)
            for _ in range(45):
                await asyncio.sleep(3)
                status = (await client.get("http://127.0.0.1:8002/api/extension-searches/" + ticket["id"], headers={"Authorization": "Bearer " + ticket["token"]})).json()
                observation = await evaluate("({phase:activeJob.diagnosticPhase,error:activeJob.inspectionError,scroll:activeJob.lastScroll,frameProbe:activeJob.frameProbe,probeNetwork:activeJob.probeNetwork,detection:activeJob.detection,captureAttempted:activeJob.captureAttempted,captureFailure:activeJob.captureFailure,requests:[...activeJob.requests.values()].filter(r=>r.type!=='main_frame').map(r=>({pub:new URL(r.url).searchParams.get('pub_id'),slot:new URL(r.url).searchParams.get('slotid'),status:r.status,frame:r.frame_id,document:r.document_id,completed:r.completed})),attempts:activeJob.attempts})")
                print(json.dumps({"state": status["state"], **observation}), flush=True)
                (work / "observations.json").write_text(json.dumps(observation, indent=2))
                if status["state"] == "completed":
                    break
            try:
                image = await evaluate("chrome.tabs.captureVisibleTab(activeJob.windowId,{format:'png'})")
                (work / "publisher-diagnostic.png").write_bytes(base64.b64decode(image.split(",", 1)[1]))
            except TimeoutError:
                print("Diagnostic screenshot unavailable; no ad evidence claimed.", flush=True)
            print("Diagnostic folder:", work, flush=True)
    finally:
        if process:
            process.terminate()
            await asyncio.to_thread(process.wait, 10)
        server.should_exit = True
        await asyncio.wait_for(task, 10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--publisher-id", required=True)
    parser.add_argument("--slot-id", required=True)
    parser.add_argument("--extension-source")
    args = parser.parse_args()
    asyncio.run(main(args.url, args.publisher_id, args.slot_id, args.extension_source))
