"""Explicit beforeunload decisions on disposable editor documents only."""

import asyncio
import json

import browser as b

LEAVE = {"mode": "accept_beforeunload"}
ALLOW = {"accept_confirm_contains": "Leave"}
DEFER = {"mode": "defer"}


def page(path):
    if path == "/root":
        return b"""<!doctype html><a id=blank target="_blank" href="/report">Report</a>
        <button id=spawn onclick="window.open('/report')">Open</button>
        <button id=protected onclick="window.open('/editor')">Edit</button>"""
    if path == "/report":
        return b"""<!doctype html><input id=i><button id=self onclick="window.close()">Close</button>"""
    if path == "/editor":
        return b"""<!doctype html><input id=i><button id=go onclick="location.href='/done'">Leave</button>
        <button id=ask onclick="out.value=String(confirm('Leave now?'))">Confirm</button>
        <button id=prompted onclick="out.value=String(prompt('Leave?'))">Prompt</button>
        <input id=out><script>
        addEventListener('beforeunload',e=>{e.preventDefault();e.returnValue='Leave?'})
        </script>"""
    return b"<!doctype html><p id=done>destination</p>"


def physical(tab):
    return next(
        (p["url"] for p in b.pages() if p["targetId"] == tab["target_id"]), None
    )


def state(tab):
    return next(
        (s, d)
        for lease, target, s, d in b.rows(
            "SELECT lease_id,target_id,state,dirty_state FROM leases"
        )
        if lease == tab["lease_id"] and target == tab["target_id"]
    )


def failed(r, code, kind=None):
    assert r["error"]["message"] == code, r
    if kind:
        d = r["error"]["data"]
        assert d["dialog_type"] == kind and d["handled"] == "dismissed", d


def accepted(result):
    d = result.get("dialog", {})
    assert d.get("type") == "beforeunload" and d["handled"] == "accepted", result


def draft(c, **opts):
    tab = c.new("/editor", **opts)
    assert b.fill(c, tab["lease_id"], "draft") == "draft"
    assert state(tab) == ("active", "dirty")
    return tab


def guards(c):
    c.p.stdin.write(
        json.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 3}).encode() + b"\n"
    )
    c.p.stdin.flush()
    props = {
        t["name"]: t["inputSchema"].get("properties", {})
        for t in json.loads(c.p.stdout.readline())["result"]["tools"]
    }
    leave = props["tabs"]["dialog_policy"]
    assert leave == {
        "type": "object",
        "properties": {"mode": {"const": "accept_beforeunload"}},
        "required": ["mode"],
        "additionalProperties": False,
    }
    for item in [
        props["act"],
        props["navigate"],
        props["run_plan"]["steps"]["items"]["properties"],
    ]:
        assert leave in item["dialog_policy"]["oneOf"]
    denied = [
        ("tabs", "open", LEAVE),
        ("tabs", "list", LEAVE),
        ("tabs", "close", ALLOW),
        ("tabs", "close", DEFER),
        ("tabs", "close", dict(LEAVE, unexpected=True)),
        ("tabs", "close", None),
        ("work_item", "prepare", LEAVE),
        ("work_item", "submit", LEAVE),
        ("work_item", "reconcile", LEAVE),
        ("transfer", "upload", LEAVE),
        *[
            ("workspace_cleanup", act, LEAVE)
            for act in ("begin", "check", "finish", "inventory")
        ],
    ]
    for name, action, policy in denied:
        failed(
            c.raw(name, action=action, dialog_policy=policy), "INVALID_DIALOG_POLICY"
        )
    assert not b.portfile.exists()
    b.stage("policy_schema", tools=4, cold_denials=len(denied))


def closes(c):
    clean = c.new("/editor")
    asyncio.run(b.activate_fixture(clean["target_id"]))
    check = c.call("workspace_cleanup", action="check")
    assert check["closed"] == 0 and physical(clean) == b.site + "/editor"
    assert state(clean) == ("active", "dirty")
    assert c.call(
        "tabs",
        action="close",
        lease_id=clean["lease_id"],
        force=True,
        dialog_policy=LEAVE,
    )["closed"]
    normal = c.new("/done")
    result = c.call(
        "tabs", action="close", lease_id=normal["lease_id"], dialog_policy=LEAVE
    )
    assert (
        result["closed"]
        and physical(normal) is None
        and state(normal) == ("closed", "clean")
    )
    times = []
    for i in range(10):
        tab = draft(c, tier="durable" if i % 2 else "ephemeral")
        lease = tab["lease_id"]

        def close(lease=lease, **opts):
            return c.raw("tabs", action="close", lease_id=lease, **opts)

        failed(close(), "DIRTY_PRESERVED")
        failed(close(dialog_policy=LEAVE), "DIRTY_PRESERVED")
        failed(close(force=True), "DIALOG_BLOCKED", "beforeunload")
        assert c.call("workspace_cleanup", action="check")["closed"] == 0
        assert physical(tab) == b.site + "/editor" and state(tab) == ("active", "dirty")
        assert b.item_value(c, lease) == "draft"
        start = b.clock()
        r = close(force=True, dialog_policy=LEAVE)
        times.append(b.ms(start))
        assert "result" in r and r["result"]["structuredContent"]["closed"], r
        assert physical(tab) is None and state(tab) == ("closed", "dirty")
        assert (lease, tab["target_id"]) in b.rows(
            "SELECT lease_id,target_id FROM forced_closures"
        )
    b.stage(
        "closes",
        closed=len(times),
        physical=len(times),
        sqlite_receipts=len(times),
        denied_default=len(times),
        dirty_preserved=2 * len(times),
        clean_auto_blocked=True,
        clean_normal=True,
        ms=times,
    )


def boundaries(c):
    tab = draft(c)
    lease = tab["lease_id"]
    for ref, kind, value in [
        ("#ask", "confirm", "false"),
        ("#prompted", "prompt", "null"),
    ]:
        failed(
            c.raw("act", kind="click", lease_id=lease, ref=ref, dialog_policy=LEAVE),
            "DIALOG_BLOCKED",
            kind,
        )
        assert b.item_value(c, lease, "#out") == value
    for policy in [ALLOW, DEFER]:
        failed(
            c.raw(
                "navigate",
                lease_id=lease,
                action="goto",
                url=b.site + "/done",
                dialog_policy=policy,
            ),
            "DIALOG_BLOCKED",
            "beforeunload",
        )
        assert b.item_value(c, lease) == "draft"
    plan = c.call(
        "run_plan",
        lease_id=lease,
        steps=[{"op": "work_submit", "dialog_policy": LEAVE}],
    )
    assert (
        not plan["ok"]
        and plan["code"] == "INVALID_DIALOG_POLICY"
        and not plan["dispatched"]
    ), plan
    # A policy unused by one action must not leak into the next.
    c.call(
        "act",
        kind="fill",
        ref="#i",
        value="retained",
        lease_id=lease,
        dialog_policy=LEAVE,
    )
    failed(
        c.raw("tabs", action="close", lease_id=lease, force=True),
        "DIALOG_BLOCKED",
        "beforeunload",
    )
    assert b.item_value(c, lease) == "retained"
    assert c.call(
        "tabs", action="close", lease_id=lease, force=True, dialog_policy=LEAVE
    )["closed"]
    b.stage(
        "boundaries",
        confirm=False,
        prompt="null",
        work_submit_rejected=True,
        legacy_dismissals=2,
        unused_expired=True,
    )


def navigation(c):
    outcomes = {}
    for action in ["goto", "reload", "back", "forward"]:
        if action == "back":
            tab = c.new("/done")
            c.call(
                "navigate",
                lease_id=tab["lease_id"],
                action="goto",
                url=b.site + "/editor",
            )
        else:
            tab = c.new("/editor")
        lease = tab["lease_id"]
        if action == "forward":
            c.call("navigate", lease_id=lease, action="goto", url=b.site + "/done")
            c.call("navigate", lease_id=lease, action="back")
        assert b.fill(c, lease, "verified") == "verified"
        args = {"url": b.site + "/done"} if action == "goto" else {}
        r = c.call(
            "navigate", lease_id=lease, action=action, dialog_policy=LEAVE, **args
        )
        accepted(r)
        expected = b.site + ("/editor" if action == "reload" else "/done")
        assert r["navigated"] and physical(tab) == r["final_url"] == expected, r
        outcomes[action] = r["dialog"]["handled"]
        print(action, outcomes[action], flush=True)
        assert c.call(
            "tabs", action="close", force=True, lease_id=lease, dialog_policy=LEAVE
        )["closed"]
    b.stage("navigation", **outcomes)


def inputs(c):
    outcomes = {}
    for op in ["click", "press", "plan_click", "plan_navigate"]:
        tab = draft(c)
        lease = tab["lease_id"]
        params = {"dialog_policy": LEAVE, "ref": "#go"}
        if op == "press":
            params["value"] = "Enter"
        if op.startswith("plan"):
            step = (
                {"op": "click", **params}
                if op == "plan_click"
                else {
                    "op": "navigate",
                    "action": "goto",
                    "url": b.site + "/done",
                    "dialog_policy": LEAVE,
                }
            )
            plan = c.call("run_plan", lease_id=lease, steps=[step])
            assert plan["ok"] and plan["completed_steps"] == 1, plan
            r = plan["results"][0]
        else:
            r = c.call("act", kind=op, lease_id=lease, **params)
        assert r.get("dispatched") or r.get("navigated"), r
        accepted(r)
        b.wait(lambda tab=tab: physical(tab) == b.site + "/done")
        outcomes[op] = r["dialog"]["handled"]
        print(op, outcomes[op], flush=True)
        assert c.close(lease)["closed"]
    b.stage("inputs", **outcomes)


def popup_event(c, parent, owner="mine", **extra):
    r = c.call(
        "wait_event", event="popup_opened", target_id=parent, timeout_ms=3000, **extra
    )
    assert r["matched"] and r["opener_id"] == parent and r["ownership"] == owner, r
    if owner == "mine":
        assert r["lease_id"] and state(r) == ("active", "clean")
    else:
        assert "lease_id" not in r
    return r


def click(c, tab, ref):
    result = c.call("act", kind="click", ref=ref, lease_id=tab["lease_id"])
    assert result["dispatched"], result


def child_of(target, path="/report"):
    return b.wait(
        lambda: next(
            (
                p["targetId"]
                for p in b.pages()
                if p.get("openerId") == target and p["url"] == b.site + path
            ),
            None,
        )
    )


def listed(c):
    return {t["target_id"]: t for t in c.call("tabs", action="list")["tabs"]}


def active_ids():
    return {t for (t,) in b.rows("SELECT target_id FROM leases WHERE state='active'")}


def children(c):
    root = c.new("/root", tier="durable", work_key="root", label="editor")
    parent = root["target_id"]
    # Do not observe via the broker until both descendants exist.
    click(c, root, "#blank")
    middle = child_of(parent)
    assert asyncio.run(b.activate_fixture(middle, open_report=True))
    leaf = child_of(middle)
    assert {middle, leaf}.isdisjoint(active_ids())
    first = popup_event(c, parent)
    assert first["target_id"] == middle and {middle, leaf} <= active_ids()
    last = popup_event(c, middle)
    assert last["target_id"] == leaf
    rows = listed(c)
    for item in (first, last):
        r = rows[item["target_id"]]
        assert r["ownership"] == "mine" and r["lease_id"] == item["lease_id"]
        assert r["tier"] == "ephemeral" and r["dirty"] == "clean"
        assert r["work_key"] is None and r["label"] is None
    assert b.fill(c, last["lease_id"], "edit") == "edit"
    assert state(last) == ("active", "dirty")
    nav = c.call(
        "navigate", lease_id=last["lease_id"], action="goto", url=b.site + "/done"
    )
    assert nav["navigated"] and physical(last) == b.site + "/done"
    assert c.close(last["lease_id"])["closed"] and physical(last) is None
    assert c.call("tabs", action="close", lease_id=first["lease_id"])["closed"]
    b.stage(
        "chain",
        depth=2,
        blank=True,
        window_open=True,
        first_wait_adopted=2,
        direct_actions=3,
    )

    # Each route must work without a preceding list or popup wait.
    for route in ("check", "finish", "hook", "inventory", "browser_status"):
        click(c, root, "#spawn")
        target = child_of(parent)
        assert target not in active_ids()
        if route in ("browser_status", "inventory"):
            report = (
                c.call("browser_status")
                if route == "browser_status"
                else c.call("workspace_cleanup", action="inventory")
            )
            assert report["active"] == 2 and report["clean_ephemeral"] == 1, report
            assert target in active_ids()
            report = c.call("workspace_cleanup", action="check")
        else:
            report = (
                c.hook()
                if route == "hook"
                else c.call("workspace_cleanup", action=route)
            )
        assert report["closed"] == 1 and report["cleanupVerified"], report
        assert physical({"target_id": target}) is None and target not in active_ids()
        assert physical(root) == b.site + "/root"
    b.stage(
        "no_list",
        check=True,
        finish=True,
        hook=True,
        inventory=True,
        browser_status=True,
        closed=5,
    )

    click(c, root, "#spawn")
    edited = popup_event(c, parent)
    assert b.fill(c, edited["lease_id"], "draft") == "draft"
    click(c, root, "#protected")
    protected = popup_event(c, parent)
    b.wait(lambda: physical(protected) == b.site + "/editor")
    assert asyncio.run(b.activate_fixture(protected["target_id"]))
    report = c.call("workspace_cleanup", action="check")
    assert report["closed"] == 0 and report["clean_ephemeral"] == 0, report
    for tab in (edited, protected):
        assert state(tab) == ("active", "dirty") and physical(tab)
    assert b.item_value(c, edited["lease_id"]) == "draft"
    failed(
        c.raw(
            "tabs", action="close", lease_id=protected["lease_id"], dialog_policy=LEAVE
        ),
        "DIRTY_PRESERVED",
    )
    failed(
        c.raw("tabs", action="close", lease_id=protected["lease_id"], force=True),
        "DIALOG_BLOCKED",
        "beforeunload",
    )
    assert c.call(
        "tabs",
        action="close",
        lease_id=protected["lease_id"],
        force=True,
        dialog_policy=LEAVE,
    )["closed"]
    assert physical(protected) is None and c.close(edited["lease_id"])["closed"]
    b.stage("protected_children", dirty=1, beforeunload=1, explicit_close=True)

    other = b.Client(str(b.uuid.uuid4()))
    click(c, root, "#spawn")
    target = child_of(parent)
    assert target not in active_ids()
    foreign = listed(other)[target]
    assert foreign["ownership"] == "other_task" and not foreign.get("lease_id")
    assert popup_event(other, parent, "other_task")["target_id"] == target
    mine = listed(c)[target]
    assert mine["ownership"] == "mine" and mine["lease_id"]
    assert popup_event(c, parent)["lease_id"] == mine["lease_id"]
    lease = mine["lease_id"]
    for name, args in [
        ("tabs", {"action": "close", "force": True}),
        ("act", {"kind": "click", "ref": "#self"}),
        ("navigate", {"action": "reload"}),
    ]:
        failed(other.raw(name, lease_id=lease, **args), "LEASE_NOT_FOUND")
    assert (
        other.call("workspace_cleanup", action="check")["closed"] == 0
        and physical(mine) == b.site + "/report"
    )
    assert c.call("workspace_cleanup", action="check")["closed"] == 1
    b.stage("other_first", writes_denied=3, hidden_id=True, preserved=True)

    unmanaged = asyncio.run(
        b.independent(
            "Target.createTarget", {"url": b.site + "/root", "background": True}
        )
    )["targetId"]
    b.wait(lambda: physical({"target_id": unmanaged}) == b.site + "/root")
    assert asyncio.run(b.activate_fixture(unmanaged, open_report=True))
    descendant = child_of(unmanaged)
    assert popup_event(c, unmanaged, "unmanaged")["target_id"] == descendant
    assert c.call("workspace_cleanup", action="check")["closed"] == 0
    rows = listed(c)
    for t in (unmanaged, descendant):
        assert rows[t]["ownership"] == "unmanaged" and not rows[t].get("lease_id")
        assert t not in active_ids() and physical(rows[t])
    b.stage("unmanaged", preserved=2)

    plan = c.call(
        "run_plan",
        lease_id=root["lease_id"],
        steps=[
            {"op": "click", "ref": "#spawn"},
            {"op": "wait", "event": "popup_opened"},
        ],
    )
    assert plan["ok"], plan
    item = plan["results"][1]
    assert (
        item["ownership"] == "mine"
        and item["lease_id"]
        and state(item) == ("active", "clean")
    )
    b.wait(lambda: physical(item) == b.site + "/report")
    click(c, item, "#self")
    report = c.call("wait_event", event="target_closed", target_id=item["target_id"])
    assert report["closed"] and physical(item) is None
    assert state(item)[0] == "expired"
    report = c.call("browser_status")
    assert report["active"] == 1 and report["clean_ephemeral"] == 0, report
    assert active_ids() == {parent}
    assert c.close(root["lease_id"])["closed"]
    assert not active_ids()
    b.stage("auto_expire", plan_wait=True, expired=1, ghosts=0)


def run(c):
    guards(c)
    closes(c)
    boundaries(c)
    navigation(c)
    inputs(c)
    children(c)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
