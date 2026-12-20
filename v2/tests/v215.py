"""Explicit handoff of disposable, independently created Neo tabs."""

import asyncio
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import browser as b
import v212
import v213


def page(path):
    if path.startswith("/spa"):
        return b"""<!doctype html><input id=i>
        <button id=spawn onclick="window.open('/report')">Open</button>
        <script>window.__spaState=crypto.randomUUID();</script>"""
    return v213.page(path)


def claim(c, target, **args):
    return c.call("tabs", action="claim", target_id=target, **args)


def deny(c, target, code, **args):
    v213.failed(c.raw("tabs", action="claim", target_id=target, **args), code)


def external(c, url):
    target = asyncio.run(
        b.independent("Target.createTarget", {"url": url, "background": True})
    )["targetId"]
    b.wait(lambda: v213.physical({"target_id": target}) == url)
    b.wait(lambda: v213.listed(c).get(target, {}).get("session_state") == "ready")
    assert v213.listed(c)[target]["ownership"] == "unmanaged"
    return target


async def observe(target, seed=False):
    # Independent test client only. The claim operation must preserve this document.
    rec, url = b.live()
    assert rec == b.identity(rec["pid"])
    async with (
        b.aiohttp.ClientSession(trust_env=False) as http,
        http.ws_connect(url) as ws,
    ):

        async def call(i, method, params, sid=None):
            await ws.send_json(
                {
                    "id": i,
                    "method": method,
                    "params": params,
                    **({"sessionId": sid} if sid else {}),
                }
            )
            while True:
                msg = await ws.receive_json(timeout=4)
                if msg.get("id") == i:
                    return msg["result"]

        sid = (
            await call(
                1, "Target.attachToTarget", {"targetId": target, "flatten": True}
            )
        )["sessionId"]
        loader = (await call(2, "Page.getFrameTree", {}, sid))["frameTree"]["frame"][
            "loaderId"
        ]
        setup = (
            "window.__spaState={step:3,id:crypto.randomUUID()};document.querySelector('#i').value='manual';"
            if seed
            else ""
        )
        value = await call(
            3,
            "Runtime.evaluate",
            {
                "expression": setup
                + "[window.__spaState,document.querySelector('#i').value,performance.timeOrigin,location.href]",
                "returnByValue": True,
            },
            sid,
        )
        return [loader, *value["result"]["value"]]


def guards(c, h, other):
    tools = h.raw("tools/list")["result"]["tools"]
    schema = next(t["inputSchema"] for t in tools if t["name"] == "tabs")
    assert schema["additionalProperties"] is False
    assert "claim" in schema["properties"]["action"]["enum"]
    assert schema["properties"]["target_id"] == {"type": "string", "minLength": 1}
    v212.rejected(
        h.raw("tabs", action="claim", target_id="x"), -32602, "TASK_ID_REQUIRED"
    )
    v212.rejected(
        c.raw("tabs", action="claim", target_id="x", task_id=other.task),
        -32006,
        "TASK_SCOPE_MISMATCH",
    )
    deny(c, "x", "INVALID_DIALOG_POLICY", dialog_policy=v213.LEAVE)
    v213.failed(c.raw("tabs", action="claim"), "INVALID_PARAMS")
    for value in (None, "", 7, " "):
        deny(c, value, "INVALID_PARAMS")
    invalid = [
        {"url": None},
        {"lease_id": "id"},
        {"force": False},
        {"scope": "mine"},
        {"tier": "other"},
        {"tier": None},
        {"work_key": " "},
        {"work_key": True},
        {"work_key": ""},
    ]
    for args in invalid:
        deny(c, "x", "INVALID_PARAMS", **args)
    for value in ("a\n", "x" * 181, 3):
        deny(c, "x", "INVALID_LABEL", label=value)
    deny(c, "x", "TARGET_NOT_FOUND")
    assert not b.portfile.exists()
    b.stage(
        "guards",
        schema=True,
        task_guards=2,
        invalid_params=len(invalid) + 5,
        invalid_label=3,
        policy_rejected=True,
        cold_no_launch=True,
    )


def handoff(c, other):
    target = external(c, b.site + "/spa?step=3&token=fixture#draft")
    original = asyncio.run(observe(target, True))
    assert original[1]["step"] == 3 and original[1]["id"] and original[2] == "manual"
    ids = {p["targetId"] for p in b.pages()}
    start = b.clock()
    tab = claim(c, target, work_key="draft", label="step 3")
    latency = b.ms(start)
    assert (
        tab["reused"] is False
        and tab["tier"] == "durable"
        and tab["target_id"] == target
    )
    assert tab["url"] == b.site + "/spa?step=3" and v213.state(tab) == (
        "active",
        "unknown",
    )
    assert original == asyncio.run(observe(target))
    assert {p["targetId"] for p in b.pages()} == ids
    lease = tab["lease_id"]
    assert lease and b.item_value(c, lease) == "manual"
    assert b.fill(c, lease, "act") == "act"
    plan = c.call(
        "run_plan", lease_id=lease, steps=[{"op": "fill", "ref": "#i", "value": "plan"}]
    )
    assert (
        plan["ok"] and plan["completed_steps"] == 1 and b.item_value(c, lease) == "plan"
    )
    original[2] = "plan"
    assert original == asyncio.run(observe(target))
    b.stage(
        "spa",
        claim_ms=latency,
        unchanged=["targets", "loader", "memory", "input", "timeOrigin", "location"],
        url_redacted=True,
        act=True,
        plan_steps=plan["completed_steps"],
    )
    again = claim(c, target, tier="ephemeral", label="ignored")
    assert (
        again["reused"]
        and again["lease_id"] == lease
        and again["tier"] == "durable"
        and again["dirty"] == "dirty"
    )
    assert v213.listed(c)[target]["label"] == "step 3"
    deny(c, target, "CONFLICT", work_key="different")
    deny(other, target, "CONFLICT")
    spare = external(c, "about:blank")
    deny(other, spare, "CONFLICT", work_key="draft")
    assert spare not in v213.active_ids()
    v213.click(c, tab, "#spawn")
    child = v213.child_of(target)
    assert child not in v213.active_ids()
    deny(other, child, "CONFLICT")
    popup = v213.popup_event(c, target)
    assert (
        popup["target_id"] == child
        and v213.listed(other)[child]["ownership"] == "other_task"
    )
    assert c.close(popup["lease_id"])["closed"]
    b.stage(
        "ownership",
        retry_same_lease=True,
        immutable_metadata=True,
        conflicts=["different_key", "other_task", "occupied_key", "unadopted_popup"],
        popup_inherited=True,
    )

    pid = b.live()[0]["pid"]
    old = b.broker
    b.broker = b.start(
        [
            b.exe / "neo-broker.exe",
            *b.args,
            "--profile-dir",
            b.profile,
            "--browser-exe",
            b.neo,
            "--upgrade",
        ]
    )
    assert old.wait(12) == 0
    after = claim(c, target, work_key="draft")
    assert (
        after == again
        and b.live()[0]["pid"] == pid
        and original == asyncio.run(observe(target))
    )
    row = v213.listed(c)[target]
    assert row["work_key"] == "draft" and row["label"] == "step 3"
    assert c.close(lease)["closed"] and v213.physical(tab) is None
    b.stage(
        "upgrade",
        same_lease=True,
        same_document=True,
        same_browser=True,
        same_metadata=True,
        forced_close=True,
    )
    return spare


def competition(c, other):
    for _ in range(5):
        target = external(c, b.site + "/report")
        barrier = threading.Barrier(2, timeout=5)

        def compete(peer, barrier=barrier, target=target):
            barrier.wait()
            return peer.raw("tabs", action="claim", target_id=target)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(compete, [c, other]))
        assert sum("error" in r for r in results) == 1, results
        winner = int("error" in results[0])
        v212.rejected(results[1 - winner], -32006, "CONFLICT")
        tab = v212.data(results[winner])
        owner = [c, other][winner]
        assert tab["reused"] is False
        assert [
            (l, t)
            for l, t, x in b.rows(
                "SELECT lease_id,task_id,target_id FROM leases WHERE state='active'"
            )
            if x == target
        ] == [(tab["lease_id"], owner.task)]
        assert owner.close(tab["lease_id"])["closed"]
    b.stage("race", rounds=5, winners=5, conflicts=5, sqlite_rows_per_round=1)


def run(c):
    h = v212.Shared()
    other = b.Client(str(uuid.uuid4()))
    guards(c, h, other)
    c.new("", tier="durable")
    deny(c, "missing", "TARGET_NOT_FOUND")
    spare = handoff(c, other)
    competition(c, other)
    durable = claim(h, spare, task_id=c.task)
    assert durable["tier"] == "durable" and durable["url"] == "about:blank"
    temp = claim(c, external(c, b.site + "/report"), tier="ephemeral")
    check = c.call("workspace_cleanup", action="check")
    assert check["closed"] == 0 and check["cleanupVerified"]
    assert (
        v213.state(durable) == ("active", "unknown")
        and v213.physical(durable) == "about:blank"
    )
    assert v213.state(temp)==("active","unknown") and v213.physical(temp)==b.site+"/report"
    assert c.close(temp["lease_id"])["closed"]
    assert c.close(durable["lease_id"])["closed"] and v213.physical(durable) is None
    b.stage(
        "cleanup",
        shared=True,
        durable_unknown_preserved=1,
        ephemeral_unknown_preserved=1,
        force_closed=2,
    )
    for url in ["chrome://version/", "file:///"]:
        target = external(c, url)
        deny(c, target, "INVALID_URL")
        assert (
            target not in v213.active_ids()
            and v213.listed(c)[target]["ownership"] == "unmanaged"
        )
    b.stage("internal", invalid_url=2, leased=0)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
