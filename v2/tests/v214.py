"""Manual dialog decisions made by a second client on disposable tabs only."""

import asyncio

import browser as b
import v213


def page(path):
    if path == "/controls":
        return b"""<!doctype html><input id=i><input id=out>
        <button id=twice onclick="out.value=[confirm('Save one'),confirm('Save two')].join()">twice</button>
        <button id=focus onfocus="out.value=String(confirm('Save focus'))"
        onkeydown="if(event.key==='Enter')out.value+=','+confirm('Save key')">focus</button>
        <button id=ask onclick="out.value=String(confirm('Save now'))">ask</button>
        <button id=noop onclick="i.value=String(Number(i.value)+1)">noop</button>
        <input type=file id=file onchange="out.value=String(confirm('Save file'))">"""
    return v213.page(path)


def current(c, target):
    return v213.listed(c).get(target)


def reject_pending(c, tab):
    v213.failed(c.raw("tabs", action="skip_saved_draft", lease_id=tab["lease_id"],
                      dialog_id="unrecognized",url=b.site+"/manage/newpost/",
                      saved_draft_verified=True),"DIALOG_MISMATCH")
    for name, args in [
        ("act", {"kind": "fill", "ref": "#i", "value": "unexpected"}),
        ("navigate", {"action": "reload", "dialog_policy": v213.LEAVE}),
        ("tabs", {"action": "close", "force": True, "dialog_policy": v213.LEAVE}),
        ("run_plan", {"steps": [{"op": "click", "ref": "#ask"}]}),
    ]:
        v213.failed(c.raw(name, lease_id=tab["lease_id"], **args), "DIALOG_PENDING")


async def manual(c, tab, kind, accept):
    target = tab["target_id"]
    owned = "lease_id" in tab
    rec, url = b.live()
    assert b.identity(rec["pid"]) == rec
    async with (
        b.aiohttp.ClientSession(trust_env=False) as http,
        http.ws_connect(url) as ws,
    ):

        async def send(i, method, params, sid=None):
            await ws.send_json(
                {
                    "id": i,
                    "method": method,
                    "params": params,
                    **({"sessionId": sid} if sid else {}),
                }
            )

        replies = {}

        async def receive(i=None):
            if i is not None and i in replies:
                return replies.pop(i)
            async with asyncio.timeout(5):
                while True:
                    msg = await ws.receive_json()
                    if (
                        i is None
                        and msg.get("method") == "Page.javascriptDialogOpening"
                    ):
                        return msg["params"]
                    if "id" in msg:
                        assert "result" in msg, msg
                        if i == msg["id"]:
                            return msg["result"]
                        replies[msg["id"]] = msg["result"]

        await send(1, "Target.attachToTarget", {"targetId": target, "flatten": True})
        sid = (await receive(1))["sessionId"]
        await send(2, "Page.enable", {}, sid)
        await receive(2)
        if kind == "beforeunload":
            await send(3, "Page.close", {}, sid)
        else:
            await send(
                3,
                "Runtime.evaluate",
                {
                    "expression": f"document.querySelector('#out').value=String({kind}('test token=private-value'))",
                    "userGesture": True,
                },
                sid,
            )
        event = await receive()
        assert event["type"] == kind and event["hasBrowserHandler"]
        opened = b.clock()
        b.wait(lambda: (current(c, target) or {}).get("dialog_pending"), 2)
        row = current(c, target)
        d = row["last_dialog"]
        assert row["ownership"] == ("mine" if owned else "unmanaged")
        assert (
            d["handled"] == "manual"
            and d["type"] == kind
            and "private-value" not in str(d)
        ), d
        if owned:
            reject_pending(c, tab)
            if kind == "beforeunload" and not accept:
                assert c.call("workspace_cleanup", action="check")["closed"] == 0
        row = current(c, target)
        assert row["dialog_pending"] and row["last_dialog"] == d
        elapsed = b.ms(opened)
        caller_pending = None
        await send(4, "Page.handleJavaScriptDialog", {"accept": accept}, sid)
        if kind == "beforeunload" and accept:
            b.wait(lambda: current(c, target) is None)
        else:
            await receive(4)
            caller_pending = 3 not in replies
            b.wait(lambda: not current(c, target)["dialog_pending"])
            if owned:
                # Release the other CDP client directly on dialog acknowledgement.
                await ws.close()
                # Exercise the next real action without draining
                # the independent JS caller. No readiness probe or grace period.
                start = b.clock()
                if kind == "beforeunload":
                    assert b.fill(c, tab["lease_id"], "resumed") == "resumed"
                else:
                    v213.click(c, tab, "#noop")
                immediate = b.ms(start)
        return {
            "type": kind,
            "owned": owned,
            "accepted": accept,
            "pending_ms": elapsed,
            "caller_reply_outstanding_at_ack": caller_pending,
            "immediate_ms": immediate
            if owned and not (kind == "beforeunload" and accept)
            else None,
            "browser_handler": event.get("hasBrowserHandler"),
            "rejections": 4 if owned else 0,
        }


def close_cases(c, owned):
    if owned:
        tab = c.new("/editor")
    else:
        target = asyncio.run(
            b.independent(
                "Target.createTarget", {"url": b.site + "/editor", "background": True}
            )
        )["targetId"]
        tab = {"target_id": target}
    target = tab["target_id"]
    b.wait(
        lambda: (
            (current(c, target) or {}).get("url") == b.site + "/editor"
            and current(c, target)["session_state"] == "ready"
        )
    )
    assert asyncio.run(b.activate_fixture(target))
    cancel = asyncio.run(manual(c, tab, "beforeunload", False))
    assert v213.physical(tab) == b.site + "/editor"
    assert b.content(c.call("read", target_id=target))["elements"]
    if owned:
        assert v213.state(tab) == ("active", "dirty")
        assert b.fill(c, tab["lease_id"], "retained") == "retained"
        assert b.item_value(c, tab["lease_id"]) == "retained"
    else:
        assert target not in v213.active_ids()
    assert asyncio.run(b.activate_fixture(target))
    leave = asyncio.run(manual(c, tab, "beforeunload", True))
    assert v213.physical(tab) is None
    assert target not in v213.active_ids()
    if owned:
        assert v213.state(tab) == ("expired", "dirty")
    b.stage("owned" if owned else "unmanaged", cancel=cancel, leave=leave, ghosts=0)


def controls(c):
    tab = c.new("/controls")
    l = tab["lease_id"]
    manual_cases = []
    for kind, choice, value in [
        ("confirm", False, "false"),
        ("confirm", True, "true"),
        ("prompt", False, "null"),
        ("alert", True, "undefined"),
    ]:
        manual_cases.append(asyncio.run(manual(c, tab, kind, choice)))
        assert b.item_value(c, l, "#out") == value
    b.stage("manual_js", cases=manual_cases)
    allow = {"accept_confirm_contains": "Save"}
    click = c.raw("act", lease_id=l, kind="click", ref="#twice", dialog_policy=allow)
    v213.failed(
        click,
        "DIALOG_BLOCKED",
        "confirm",
    )
    assert b.item_value(c, l, "#out") == "true,false"
    v213.failed(
        c.raw(
            "act",
            lease_id=l,
            kind="press",
            ref="#focus",
            value="Enter",
            dialog_policy=allow,
        ),
        "DIALOG_BLOCKED",
        "confirm",
    )
    actual = b.item_value(c, l, "#out")
    assert actual == "false,true", actual
    plan = c.call(
        "run_plan",
        lease_id=l,
        steps=[
            {"op": "click", "ref": "#noop", "dialog_policy": allow},
            {"op": "click", "ref": "#ask"},
        ],
    )
    assert (
        not plan["ok"] and plan["step_index"] == 1 and plan["code"] == "DIALOG_BLOCKED"
    ), plan
    assert b.item_value(c, l, "#out") == "false"
    file = b.root / "fixture.txt"
    file.write_text("test", encoding="ascii")
    v213.failed(
        c.raw(
            "transfer",
            lease_id=l,
            action="upload",
            verify_mode="files",
            ref="#file",
            path=str(file),
        ),
        "DIALOG_BLOCKED",
        "confirm",
    )
    assert b.item_value(c, l, "#out") == "false"
    b.stage(
        "armed",
        twice="true,false",
        focus=actual,
        plan_expired=True,
        upload_dismissed=True,
    )
    assert c.close(l)["closed"]


def run(c):
    parking = c.new("", tier="durable")
    close_cases(c, True)
    close_cases(c, False)
    controls(c)
    assert c.close(parking["lease_id"])["closed"]
    assert not v213.active_ids()


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
