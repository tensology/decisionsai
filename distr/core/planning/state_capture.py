"""Isolated read-only state captures. The caller owns the browser and promotion."""
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError
from .layout_probe import PROBE_JS

SIZES = {"desktop": (1280, 800), "phone": (390, 844)}
CLOCK = "2026-12-28T12:00:00.000Z"
UNSAFE = re.compile(r"(?:^|/)(?:logout|signout|delete|remove|activate|verify|confirm|submit|pay\w*|checkout|return\w*|cancel|unsubscribe|callback|update|save|flush|reset|send|create|add|track|client-error|admin|account)(?:/|$)", re.I)


@dataclass(frozen=True)
class Job:
    page_id: str
    origin: str
    path: str
    role: str
    state: str
    viewport: str
    final: str
    landmark: str
    control: str
    fixture: str = "public"
    consent: str = "clear"
    expected: str = "page"
    timeout: int = 18000


def path_of(url):
    return urlsplit(url).path.rstrip("/") or "/"


def destination(url, job):
    path = path_of(url)
    return path if path in {job.path, job.final, "/login", "/admin/login", "/shop/basket"} else "unexpected"


def classify(job, *, status, final, login, error, shell, matched, control, role_ok, overlay, broken):
    if status in (401, 403) or login:
        if job.expected == "denied" and status in (401, 403) and role_ok and final == job.final:
            return "denied"
        if job.expected == "login" and login and final == job.final and matched and control and status == 200:
            return "login_transition" if not error and not shell and role_ok else "unverified_transition"
        if job.role != "guest":
            return "expired_session"
        if job.path != "/login":
            return "login_wall"
    if status != 200:
        return "http_error"
    if job.path == "/login" and not login:
        return "missing_login"
    if final != job.final:
        return "unexpected_destination"
    if error:
        return "error_page"
    if shell:
        return "loading_or_empty"
    if not role_ok:
        return "unverified_role"
    if not matched or not control or job.expected in {"denied", "login"}:
        return "missing_landmark"
    if overlay != (job.consent == "overlay"):
        return "consent_mismatch"
    if broken:
        return "broken_image"
    return "transition" if job.expected == "transition" else "verified"


# All reading and masking happens inside the isolated context. Only booleans,
# dimensions, generic tag names and counts leave it.
PROBE = r"""({landmark,control}) => {
 const visible = e => !!e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
 const any = s => [...document.querySelectorAll(s)].some(visible);
 const root = document.querySelector('main,[role=main]') || document.body;
 const txt = root.innerText.trim(), heads = [...document.querySelectorAll('h1,h2,h3,[role=heading]')].filter(visible);
 const heading = heads.map(h=>h.innerText.trim()).join('\n');
 const pattern = new RegExp(landmark,'im');
 const imgs = [...document.images].filter(visible).filter(i=>i.currentSrc||i.getAttribute('src'));
 const login = any('input[type=password]') && /sign in|log ?in/i.test(heading+' '+document.title);
 return {login, heading_count:heads.length, matched:pattern.test(heading)||pattern.test(txt),
   control:any(control), terms:any('#terms-dialog-title'), overlay:any('#cookie-title,#terms-dialog-title,[id*=cookie-banner],[aria-label="Cookie consent"]'),
   shell:txt.length<12 || /^(?:loading|please wait)[.… ]*$/im.test(heading) || /^(loading|please wait)[.… ]*$/i.test(txt),
   error:/^(?:failed to load|unable to load|could not load|404\b|this page hit a problem|product details unavailable|product not found|page not found|internal server error|something went wrong|bad gateway|access denied|application error|orders could not be loaded)/im.test(heading+'\n'+txt.slice(0,3000)),
   broken:imgs.filter(x=>x.complete&&!x.naturalWidth).length,
   pending:imgs.filter(x=>!x.complete).length, images:imgs.length,
   fonts:document.fonts.status, font:getComputedStyle(document.body).fontFamily.slice(0,100),
   overflow:document.documentElement.scrollWidth-innerWidth,
   dimensions:[root.scrollWidth,root.scrollHeight,document.body.scrollHeight,txt.length,imgs.length]};
}"""

MASK = r"""() => {
 const style = document.createElement('style');
 style.textContent='input,textarea,select,[contenteditable],iframe,video,canvas,[data-private], [data-sensitive] {visibility:hidden!important} input,textarea,select {visibility:visible!important;color:transparent!important;-webkit-text-fill-color:transparent!important;background-image:none!important}';
 document.head.append(style);
 let n = 0;
 const iter = document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 while(iter.nextNode()){
   let el=iter.currentNode.parentElement;
   if(!el||el.closest('script,style,noscript,template')) continue;
   if(/[\w.+-]+@[\w.-]+\.\w+|(?:\d[ ()+.-]*){9,}|(?:bearer|sessionid|password|token)\s*[:=]\s*\S+/i.test(iter.currentNode.nodeValue)){
     el.style.setProperty('visibility','hidden','important'); n++;
   }
 }
 return n;
}"""


def capture(browser, job, directory, allowed_origins, fixture=None, *, observe=None, follow=None):
    width, height = SIZES[job.viewport]
    result = dict(status="blocked", size=[width, height], browser=browser.version,
                  locale="en-ZA", timezone="UTC", clock=CLOCK, scale=1, context_closed=False)
    local = job.origin == "https://fixture.invalid"
    if follow and (local or follow.origin != job.origin or follow.role != "guest" or
                   follow.fixture != "public" or UNSAFE.search(follow.path)):
        raise ValueError("unapproved follow target")
    if (job.origin not in allowed_origins or not re.fullmatch(r"https://[a-z0-9.-]+", job.origin)
            or not re.fullmatch(r"/[A-Za-z0-9_./~-]*", job.path) or ".." in job.path or "//" in job.path
            or not re.fullmatch(r"/[A-Za-z0-9_./~-]*", job.final)
            or local != (fixture is not None) or not local and (
                job.role != "guest" or UNSAFE.search(job.path) or job.fixture != "public")):
        return dict(result, reason="scope_or_role")
    result["job"]=asdict(job)
    count = Counter()
    context = browser.new_context(viewport=dict(width=width, height=height), device_scale_factor=1,
        locale=result["locale"], timezone_id="UTC", service_workers="block", accept_downloads=False,
        reduced_motion="reduce", color_scheme="light", is_mobile=job.viewport=="phone", has_touch=job.viewport=="phone")
    deadline = time.monotonic() + job.timeout/1000
    def remaining():
        left = int((deadline-time.monotonic())*1000)
        if left <= 0:
            raise TimeoutError("deadline")
        return left

    def intercept(route):
        request = route.request
        url = urlsplit(request.url)
        if local:
            return fixture.respond(route)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            count["blocked_write"] += 1
        elif (job.origin=="https://www.tensology.com" and url.scheme=="https" and
              url.netloc=="decisions.tensology.com" and request.resource_type=="image"):
            return route.continue_()
        elif url.scheme + "://" + url.netloc != job.origin:
            count["blocked_external"] += 1
        elif request.resource_type == "document" and path_of(request.url) not in {job.path, job.final, follow.path if follow else None}:
            count["blocked_navigation"] += 1
        elif UNSAFE.search(url.path):
            count["blocked_action"] += 1
        else:
            return route.continue_()
        route.abort()

    try:
        context.route("**/*", intercept)
        context.route_web_socket("**/*", lambda ws: count.update(["isolated_socket"]))
        page = context.new_page()
        context.on("page", lambda p: p.close() if p != page else None)
        page.set_default_timeout(job.timeout)
        page.clock.set_fixed_time(CLOCK)
        page.on("response", lambda r: count.update([f"http_{r.status}_{r.request.resource_type}"]) if r.status>=400 else None)
        page.on("requestfailed", lambda r: count.update(["failed_"+r.resource_type]))
        chain = result["chain"] = []
        page.on("framenavigated", lambda f: chain.append(destination(f.url,job)) if f==page.main_frame else None)
        if fixture:
            fixture.start(page)
        response = page.goto(job.origin+job.path, wait_until="domcontentloaded", timeout=remaining())
        result["http"] = response.status if response else 0
        redirects = []
        request = response.request if response else None
        while request:
            redirects.insert(0, destination(request.url,job))
            request = request.redirected_from
        result["redirects"] = redirects
        page.wait_for_timeout(min(700, remaining()))
        if job.consent == "dismiss":
            button = page.get_by_role("button",name="Reject non-essential",exact=True)
            page.wait_for_function("""() => document.querySelector('#cookie-title') ||
                 /this page hit a problem|page not found/i.test(document.body.innerText)""",timeout=min(6500,remaining()))
            if button.is_visible():
                button.click(timeout=min(4000,remaining()))
            terms = page.locator("#terms-dialog-title")
            if not page.get_by_text("This page hit a problem",exact=True).is_visible():
                terms.wait_for(state="visible",timeout=min(4000,remaining()))
                page.get_by_role("button", name="Decline", exact=True).click(timeout=min(4000,remaining()))
                terms.wait_for(state="hidden",timeout=min(4000,remaining()))
                result["consent_action"]="nonessential rejected, terms declined"
        page.evaluate("() => document.querySelectorAll('img[loading=lazy]').forEach(i=>i.loading='eager')")
        last, stable = None, 0
        while True:
            page.wait_for_timeout(min(240, remaining()))
            probe = page.evaluate(PROBE, dict(landmark=job.landmark, control=job.control))
            result.update(pending=probe["pending"],broken=probe["broken"],fonts=probe["fonts"])
            stable = stable+1 if probe["dimensions"] == last else 0
            last = probe["dimensions"]
            if stable >= 2 and probe["fonts"]=="loaded" and not probe["pending"] and (
                    not probe["shell"] or stable >= 6):
                break
        if not local and urlsplit(page.url).netloc != urlsplit(job.origin).netloc:
            result["status"]="unexpected_host"
            return result
        result.update(probe, final=destination(page.url,job), role_ok=fixture.role_ok() if fixture else True)
        status = classify(job, status=result["http"], final=result["final"], role_ok=result["role_ok"],
                          **{k:probe[k] for k in ("login","error","shell","matched","control","overlay","broken")})
        if status in {"verified","login_transition","transition"} and probe["overlay"] != (job.consent == "overlay"):
            status = "consent_mismatch"
        if status in {"verified","login_transition","denied","transition"} and probe["broken"]:
            status = "broken_image"
        result["status"] = status
        if status in {"expired_session","unverified_role","unexpected_destination","login_wall","http_error"}:
            return result
        if observe is not None:
            if status == "verified":
                result["controls"] = observe(page)
                if not follow and destination(page.url, job) != result["final"]:
                    result.pop("controls")
                    result["status"] = "unstable"
            return result
        result["redactions"] = page.evaluate(MASK)
        masked = page.evaluate(PROBE, dict(landmark=job.landmark, control=job.control))
        layout = page.evaluate(PROBE_JS, {"geometryOnly": True})
        if layout["ph"] > 24000 or layout["pw"] > 4000:
            result["status"]="oversize"
            return result
        frames = {}
        for label, full in (("viewport",False), ("full",True)):
            frames[label] = page.screenshot(full_page=full, animations="disabled", timeout=remaining())
        after = page.evaluate(PROBE, dict(landmark=job.landmark, control=job.control))
        if destination(page.url,job)!=result["final"] or any(masked[k]!=after[k] for k in ("login","overlay","broken","dimensions")):
            result["status"]="unstable"
            return result
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        for label,data in frames.items():
            digest=sha256(data).hexdigest()
            (directory/(digest+".png")).write_bytes(data)
            result[label]=digest
        result["layout"]=layout
    except TimeoutError:
        result["status"]="timeout"
        result["stage"]="assets" if result.get("pending") else "navigation_or_readiness"
    except Error:
        result["status"]="navigation_blocked" if count["blocked_navigation"] else "browser_error"
    finally:
        result["assets"]=dict(count)
        context.close()
        result["context_closed"]=True
    return result

