import json
from dataclasses import replace
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from distr.core.planning.iface_shots import capture_page_state
from distr.core.planning.state_capture import Job, classify

ORIGIN = "https://fixture.invalid"
BASE = Job("page",ORIGIN,"/orders","customer","orders","desktop","/orders","My Orders","table","offline")


class Local:
    def __init__(self, contents, authorized=True):
        self.contents = contents
        self.authorized = authorized

    def start(self, page):
        pass

    def role_ok(self):
        return self.authorized

    def respond(self, route):
        if route.request.resource_type=="document":
            return route.fulfill(content_type="text/html", body=self.contents)
        return route.fulfill(status=404)


@pytest.fixture
def browser():
    with sync_playwright() as pw:
        b=pw.chromium.launch()
        try:
            yield b
        finally:
            b.close()


def check(browser, path, job, markup, authorized=True):
    r=capture_page_state(browser,job,path,allowed_origins={ORIGIN},fixture=Local(markup,authorized))
    assert r["context_closed"] and not browser.contexts
    return r


@pytest.mark.parametrize("route",["/orders","/profile","/quote","/returns"])
def test_login_cannot_be_private_page(browser,tmp_path,route):
    result=check(browser,tmp_path,replace(BASE,path=route,final=route),
                 "<h1>Login</h1><input type=password><button>Sign in</button>")
    assert result["status"]=="expired_session" and not list(tmp_path.iterdir())


def test_timeout(browser,tmp_path):
    assert check(browser,tmp_path,replace(BASE,timeout=100),"<main>waiting</main>")["status"]=="timeout"


MARKUP="""<h1>My Orders</h1><table><tr><td>Example order</td></tr></table>"""


def test_broken_image(browser,tmp_path):
    result=check(browser,tmp_path,BASE,MARKUP+'<img src="/missing" width=90 height=90>')
    assert result["status"]=="broken_image" and result["broken"]==1


def test_redaction_and_socket_isolation(browser,tmp_path):
    for size in ("desktop","phone"):
        r=check(browser,tmp_path,replace(BASE,viewport=size),MARKUP+"""
        <input value="personal-value"><p>private@example.test</p>
        <script>localStorage.setItem("test","do-not-export");new WebSocket("wss://fixture.invalid/test")</script>""")
        assert r["status"]=="verified" and r["assets"]["isolated_socket"]==1
        assert r["redactions"] and set(r["layout"]["records"][0])=={"k","p","t","r"}
        assert all(x not in json.dumps(r) for x in ("private@example.test","personal-value","do-not-export"))


def test_role_and_scope(browser,tmp_path):
    assert check(browser,tmp_path,BASE,MARKUP,False)["status"]=="unverified_role"
    for job in (BASE,replace(BASE,origin="https://example.test",role="guest",fixture="public",path="/shop/checkout")):
        r=capture_page_state(browser,job,tmp_path,allowed_origins={job.origin})
        assert r["status"]=="blocked" and not browser.contexts


@pytest.mark.parametrize("change,reason", [
    ({"error": True},"error_page"),({"shell":True},"loading_or_empty"),
    ({"matched":False},"missing_landmark"),({"control":False},"missing_landmark"),
    ({"overlay":True},"consent_mismatch"),({"status":404},"http_error"),
    ({"final":"/"},"unexpected_destination")])
def test_failure_modes(change,reason):
    inputs=dict(status=200,final="/orders",login=False,error=False,shell=False,matched=True,
                control=True,role_ok=True,overlay=False,broken=0)
    assert classify(BASE,**(inputs|change))==reason


def test_audit_rejects_tampered_frames_and_missing_viewport(browser,tmp_path):
    from distr.core.planning.state_audit import audit
    manifest=dict(project=7, inventory="revision", published=False, ended="done", results=[])
    inv=dict(project=7,name="shop",templates=[{"id":"page"}],dry_runs=["revision"]*2)
    folder=tmp_path/"batch"
    (folder/"geometry").mkdir(parents=True)
    from hashlib import sha256
    for size in ("desktop","phone"):
        r=check(browser,folder/"images",replace(BASE,viewport=size),MARKUP)
        layout=json.dumps(r.pop("layout"),sort_keys=True)
        r["geometry"]=sha256(layout.encode()).hexdigest()
        (folder/"geometry"/(r["geometry"]+".json")).write_text(layout)
        manifest["results"].append(r)
    path=folder/"catalogue.json"
    path.write_text(json.dumps(manifest))
    assert audit(folder,inv)["attempts"]==2
    path.write_text(json.dumps(dict(manifest,results=manifest["results"][:1])))
    with pytest.raises(ValueError,match="viewport"):
        audit(folder,inv)
    path.write_text(json.dumps(manifest))
    (folder/"images"/(r["viewport"]+".png")).write_bytes(b"changed")
    with pytest.raises(ValueError,match="Changed PNG"):
        audit(folder,inv)


def test_sensitive_address_is_never_serialized(browser,tmp_path):
    job=replace(BASE,path="/orders?token=private")
    result=capture_page_state(browser,job,tmp_path,allowed_origins={ORIGIN},fixture=Local(MARKUP))
    assert result["status"]=="blocked" and "private" not in json.dumps(result)

