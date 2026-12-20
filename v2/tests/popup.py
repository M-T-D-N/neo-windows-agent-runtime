"""Exercise Chromium's popup startup handshake without an external identity provider."""

import browser as b

original = b.page


def page(path):
    if path == "/source":
        return b"""<!doctype html><button id=launch>Continue</button><input id=count value=0>
        <input id=phase value=initial><input id=focus>
        <script>
        for(const event of ['pointerdown','mousedown','mouseup','click'])
          addEventListener(event,e=>{
            phase.value+=':'+e.type+'-'+e.target.id+'-'+e.isTrusted;
          },true);
        launch.onclick=async()=>{
          document.querySelector("#focus").value=String(document.hasFocus());
          count.value=String(Number(count.value)+1);
          const response=await fetch('/ready');
          phase.value+=':fetch-'+response.status+':active-'+navigator.userActivation.isActive;
          const child=window.open('/destination','_blank','width=450,height=700');
          phase.value+=child?':opened':':denied';
        }</script>"""
    if path == "/destination":
        return b"<!doctype html><main>Popup loaded</main>"
    return original(path)


def run(c):
    durations = []
    for _ in range(3):
        source = c.new("/source")
        lease = source["lease_id"]
        before = {t["target_id"] for t in c.call("tabs", action="list")["tabs"]}
        start = b.clock()
        click = c.call("act", kind="click", ref="#launch", lease_id=lease)

        def loaded():
            children = [
                t
                for t in c.call("tabs", action="list")["tabs"]
                if t["target_id"] not in before and t["url"] == b.site + "/destination"
            ]
            return children[0] if len(children) == 1 else None

        try:
            child = b.wait(loaded, 3)
        except TimeoutError:
            b.stage(
                "popup_failure",
                cycle=len(durations),
                state=click.get("post_state"),
                count=b.item_value(c, lease, "#count"),
                phase=b.item_value(c, lease, "#phase"),
                focus=b.item_value(c, lease, "#focus"),
            )
            raise
        assert b.item_value(c, lease, "#focus") == "true"
        assert "click-launch-true" in b.item_value(c, lease, "#phase")
        assert child["ownership"] == "mine" and child["lease_id"]
        assert child["opener_id"] == source["target_id"]
        assert child["tier"] == "ephemeral" and child["dirty"] == "clean"
        assert (
            "Popup loaded"
            in b.content(c.call("read", target_id=child["target_id"]))["text"]
        )
        assert b.item_value(c, lease, "#count") == "1"
        assert len(c.call("tabs", action="list")["tabs"]) == len(before) + 1
        durations.append(b.ms(start))
    b.stage("popup", completed=len(durations), ms=durations, clicks_per_window=1)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
