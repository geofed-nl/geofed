"""The page itself: index.html, with its stylesheet and script as separate files under /static."""
import asyncio
import re

import httpx

from geofed.node import Config, create_app


def test_the_page_asks_for_its_assets_by_content_hash() -> None:
    app = create_app(Config())

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
            r = await c.get("/")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
            found = dict(re.findall(r'"/static/(app\.(?:css|js))\?v=([0-9a-f]{12})"', r.text))
            assert set(found) == {"app.css", "app.js"}
            assert "<style>" not in r.text and "<script>" not in r.text  # nothing left inline
            assert (await c.get("/contact")).text == r.text

            js = await c.get(f"/static/app.js?v={found['app.js']}")
            assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
            assert "immutable" in js.headers["cache-control"] and "loadPeers" in js.text
            css = await c.get(f"/static/app.css?v={found['app.css']}")
            assert css.headers["content-type"].startswith("text/css") and "--accent" in css.text

            assert (await c.get("/static/app.js?v=000000000000")).headers["cache-control"] == "no-cache"  # an old page
            assert (await c.get("/static/app.js")).headers["cache-control"] == "no-cache"
            assert (await c.get("/static/index.html")).status_code == 404
            assert (await c.get("/static/..%2Fnode.py")).status_code == 404

    asyncio.run(go())
