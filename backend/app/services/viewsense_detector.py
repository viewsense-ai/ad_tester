from pathlib import Path

from playwright.async_api import Error as PlaywrightError

from app.services.network_observer import redact_url

DIRECTORY = Path(__file__).resolve().parent
CANDIDATES = (DIRECTORY / "placement_candidates.js").read_text(encoding="utf-8")
STATE = (DIRECTORY / "placement_state.js").read_text(encoding="utf-8")
FRAME_CONTENT = """() => {
    const visible = node => {
        const s = getComputedStyle(node), r = node.getBoundingClientRect();
        if (s.display === 'none' || s.visibility !== 'visible' || Number(s.opacity) <= 0.1 || r.width < 8 || r.height < 8) return false;
        if (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth) return false;
        for (let parent = node.parentElement; parent; parent = parent.parentElement) {
            const style = getComputedStyle(parent);
            if (style.display === 'none' || style.visibility !== 'visible' || Number(style.opacity) <= 0.1) return false;
        }
        const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return hit === node || node.contains(hit);
    };
    if (Array.from(document.querySelectorAll('img')).some(i => visible(i) && i.complete && i.naturalWidth >= 8 && i.naturalHeight >= 8)) return true;
    if (Array.from(document.querySelectorAll('video')).some(v => visible(v) && v.readyState >= 2 && v.videoWidth >= 8)) return true;
    if (Array.from(document.querySelectorAll('svg')).some(s => visible(s) && s.querySelector('path,rect,circle,text,image'))) return true;
    return false;
}"""
FRAME_VISIBLE = """element => {
    const r = element.getBoundingClientRect(), s = getComputedStyle(element);
    if (!element.isConnected || s.visibility !== 'visible' || s.display === 'none' || Number(s.opacity) < 0.1 || r.width < 8 || r.height < 8) return false;
    if (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth) return false;
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return hit === element || element.contains(hit);
}"""


class PlacementCandidate:
    def __init__(self, element, frame, method, publisher_id, slot_id):
        self.element = element
        self.frame = frame
        self.method = method
        self.ids = {"publisherId": publisher_id, "slotId": slot_id, "method": method}

    async def state(self):
        state = await self.element.evaluate(STATE, self.ids)
        if not state.get("identity"):
            return state
        if not state.get("media"):
            for iframe in await self.element.query_selector_all("iframe"):
                if not await iframe.evaluate(FRAME_VISIBLE):
                    continue
                child = await iframe.content_frame()
                if child and await frame_has_content(child):
                    state["media"] = True
                    break
        target_box = await self.element.bounding_box()
        frame = self.frame
        while frame.parent_frame:
            owner = await frame.frame_element()
            try:
                owner_box = await owner.bounding_box()
                target_clear = False
                if target_box and owner_box:
                    target_clear = await owner.evaluate("""(element, boxes) => {
                        const r = element.getBoundingClientRect();
                        const target = boxes.target, owner = boxes.owner;
                        return [[0.5,0.5],[0.2,0.2],[0.8,0.2],[0.2,0.8],[0.8,0.8]].filter(([x,y]) => {
                            const px = target.x + target.width*x - owner.x + r.x;
                            const py = target.y + target.height*y - owner.y + r.y;
                            const hit = document.elementFromPoint(px, py);
                            return hit === element || element.contains(hit);
                        }).length >= 4;
                    }""", {"target": target_box, "owner": owner_box})
                if not target_clear or not await owner.evaluate(FRAME_VISIBLE):
                    state["visible"] = False
                    state["obstructed"] = True
                    break
            finally:
                await owner.dispose()
            frame = frame.parent_frame
        return state

    async def evidence(self, state, observer):
        return {
            "identity_match": True,
            "viewsense_network_seen": True,
            "rendered_element_verified": True,
            "association_method": self.method,
            "bounding_box": await self.element.bounding_box(),
            "frame_url": redact_url(self.frame.url),
            "visit_id": observer.visit_id,
            "network": observer.matching(self.frame, self.ids["publisherId"], self.ids["slotId"])[:12],
        }


async def frame_has_content(frame, depth=0):
    if depth > 3:
        return False
    if await frame.evaluate(FRAME_CONTENT):
        return True
    for iframe in (await frame.query_selector_all("iframe"))[:10]:
        if await iframe.evaluate(FRAME_VISIBLE):
            child = await iframe.content_frame()
            if child and await frame_has_content(child, depth + 1):
                return True
    return False


class ViewSenseDetector:
    def __init__(self, publisher_id, slot_id):
        self.publisher_id = publisher_id
        self.slot_id = slot_id
        self.identity_seen = False
        self.matching_tag_seen = False
        self.obstructed = False

    async def candidates(self, page, observer):
        result = []
        for frame in page.frames[:30]:
            try:
                exact_tag = await frame.evaluate("""ids => Array.from(document.querySelectorAll('script[data-pub-id][data-slotid]')).some(
                    s => s.getAttribute('data-pub-id') === ids.publisherId && s.getAttribute('data-slotid') === ids.slotId && /viewsense/i.test(s.src))""",
                    {"publisherId": self.publisher_id, "slotId": self.slot_id})
                self.identity_seen = self.identity_seen or exact_tag
                self.matching_tag_seen = self.matching_tag_seen or exact_tag
                handles = await frame.evaluate_handle(CANDIDATES, {"publisherId": self.publisher_id, "slotId": self.slot_id})
                try:
                    for name, item in (await handles.get_properties()).items():
                        if not name.isdigit():
                            await item.dispose()
                            continue
                        method = await (await item.get_property("method")).json_value()
                        element = (await item.get_property("element")).as_element()
                        self.identity_seen = True
                        await item.dispose()
                        if element and observer.matching(frame, self.publisher_id, self.slot_id):
                            result.append(PlacementCandidate(element, frame, method, self.publisher_id, self.slot_id))
                        elif element:
                            await element.dispose()
                finally:
                    await handles.dispose()
            except PlaywrightError:
                continue
        return result
