"""Exercise Chromium's popup startup handshake without an external identity provider."""
import browser as b

original = b.page


def page(path):
    if path == "/source":
        return b"""<!doctype html><button id=launch>Continue</button><input id=count value=0>
        <script>launch.onclick=async()=>{
          count.value=String(Number(count.value)+1);
          await fetch('/ready');
          window.open('/destination','_blank','width=450,height=700');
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
        c.call("act", kind="click", ref="#launch", lease_id=lease)

        def loaded():
            children = [
                t for t in c.call("tabs", action="list")["tabs"]
                if t["target_id"] not in before and t["url"] == b.site + "/destination"
            ]
            return children[0] if len(children) == 1 else None

        child = b.wait(loaded, 3)
        assert child["ownership"] == "mine" and child["lease_id"]
        assert child["opener_id"] == source["target_id"]
        assert child["tier"] == "ephemeral" and child["dirty"] == "clean"
        assert "Popup loaded" in b.content(c.call("read", target_id=child["target_id"]))["text"]
        assert b.item_value(c, lease, "#count") == "1"
        assert len(c.call("tabs", action="list")["tabs"]) == len(before) + 1
        durations.append(b.ms(start))
    b.stage("popup", completed=len(durations), ms=durations, clicks_per_window=1)


if __name__ == "__main__":
    b.page = page
    b.run = run
    b.main()
