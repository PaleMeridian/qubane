"""The browser on a real Docker. See test_sandbox.py for what this needs."""

import json
import os
import re
import threading
import time
import unittest

from qubane.browser import Browsers, address, difference
from qubane.sandbox import SandboxError
from tests.test_sandbox import INSTALLED, OneChat, docker

SITE = r"""
import http.server, time
PAGES = {
"/": '''<title>Shop &amp; more</title><h1>Welcome</h1><p>Some <b>bold</b> words</p><a href="/two">Second page</a> <a href="/two" target="_blank">Popup</a>
<form action="/sent" method="get"><label>Your name <input name="name"></label><input type="password" name="pw" value="hunter2" aria-label="Secret"><label><input type="checkbox" name="agree" style="opacity:0;position:absolute;width:0;height:0"> I agree</label>
<select name="land"><option value="fr">France<option value="de">Germany</select><input type="date" name="day"><textarea name="note" placeholder="Notes"></textarea><button>Send it</button></form>
<div style="cursor:pointer" onclick="this.textContent='clicked '+event.detail">A plain box</div>
<button id=c onclick="document.title=confirm('Really delete?')?'yes':'no'">Ask me</button><button onclick="alert('Hello there')">Greet</button>
<button onclick="setTimeout(()=>{late.textContent='Finally here'},700)">Slow</button><p id=late></p><button onclick="console.error('broken thing',42); null.x">Break</button>
<x-box></x-box><script>customElements.define('x-box',class extends HTMLElement{connectedCallback(){this.attachShadow({mode:'open'}).innerHTML='<button onclick="this.textContent=\\'shadow done\\'">In the shadow</button>'}})</script>
<iframe src="http://127.0.0.1:8000/frame" width=300 height=80></iframe><p style="display:none">HIDDEN</p>
<input type=file id=f onchange="this.files[0].text().then(t=>{document.title='file: '+t})"><button onclick="f.click()">Choose a file</button><a href="/file.bin" download>Get the file</a>
<div style="position:relative;width:200px;height:30px"><button style="width:200px;height:30px">Under</button><div style="position:absolute;inset:0;background:#fff">Cookie wall</div></div>
<input id=k onkeydown="this.value+=event.key+(event.ctrlKey?'^':'')+' ';event.preventDefault()" aria-label="Keys"><div style="height:3000px"></div><p>The very bottom</p>''',
"/two": "<title>Two</title><p>This is the second page</p>", "/frame": "<body style='margin:0'><button onclick=\"this.textContent='frame done'\">In the frame</button>"}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        body = b"DATA" if path == "/file.bin" else PAGES.get(path, "<title>Sent</title>" + self.path).encode()
        self.send_response(200); self.send_header("Content-Type", "application/octet-stream" if path == "/file.bin" else "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("0.0.0.0", 8000), H).serve_forever()
"""


class Address(unittest.TestCase):
    def test_address(self):
        self.assertEqual([address(a) for a in ("example.com", "localhost:3000/a", "127.0.0.1", "http://a.b", "my-host:80", "about:blank")],
                         ["https://example.com", "http://localhost:3000/a", "http://127.0.0.1", "http://a.b", "http://my-host:80", "about:blank"])
        for bad in ("file:///etc/passwd", "chrome://settings", "javascript:alert(1)"):
            self.assertRaises(SandboxError, address, bad)


@unittest.skipUnless(INSTALLED, "set QUBANE_TESTS=1 to run these")
class RealBrowser(OneChat):
    def setUp(self):
        super().setUp()
        self.browsers, self.cancel = Browsers(self.box), threading.Event()
        self.box.write_file(self.cid, "/workspace/site.py", SITE.encode())
        self.out("python3 /workspace/site.py >/tmp/log 2>&1 & sleep 1")

    def tearDown(self):
        super().tearDown()
        self.assertEqual(docker("ps", "-aq", "--filter", "label=qubane.browser=" + self.cid), "")  # it went with its chat

    def act(self, action, **given):
        began = time.time()
        content, self.extra = self.browsers.act(self.cid, self.cid, dict(given, action=action), self.cancel)
        print("%.1f %s" % (time.time() - began, action), given) if os.environ.get("SLOW") else None
        return content

    def ref(self, name, page=None):
        page = page or self.act("look")
        return int(re.search(r'\[(\d+) [\w-]+ "%s' % re.escape(name), page).group(1))

    def fails(self, why, action, **given):
        with self.assertRaises(SandboxError) as e:
            self.act(action, **given)
        self.assertIn(why, str(e.exception))

    def test_a_visit(self):
        began = time.time()
        page = self.act("open", url="localhost:8000")
        print("\n    started and opened in %.1f s" % (time.time() - began))
        self.assertTrue(page.startswith("Shop & more\nhttp://localhost:8000/\n"), page)
        for piece in ("# Welcome", "Some bold words", 'link "Second page"', 'textbox "Your name"', 'password "Secret" (filled in)', 'checkbox "I agree"', 'select "land" = "France" (choices: France, Germany)', 'clickable "A plain box"',
                      'button "In the shadow"', "--- Frame http://127.0.0.1:8000/frame", 'button "In the frame"'):
            self.assertIn(piece, page)
        self.assertNotIn("hunter2", page)
        self.assertNotIn("HIDDEN", page)
        self.assertEqual(self.act("click", ref=self.ref("A plain box", page)), "Changed on the page (+ new, - gone):\n+ [%d clickable \"clicked 1\"]" % self.ref("A plain box", page))
        self.assertEqual(self.act("hover", x=5, y=5), "Nothing changed in the page's text.")
        self.assertIn("shadow done", self.act("click", ref=self.ref("In the shadow")))
        self.assertIn("frame done", self.act("click", ref=self.ref("In the frame")))
        self.act("click", ref=self.ref("Slow"))
        self.assertIn("Finally here", self.act("wait", text="finally"))
        self.fails("covered by div", "click", ref=self.ref("Under"))
        self.fails("is a list", "click", ref=self.ref("land"))
        self.assertIn("The page showed a message: Hello there", self.act("click", ref=self.ref("Greet")))
        self.act("click", ref=self.ref("Break"))
        log = self.act("console")
        self.assertTrue("error: broken thing 42" in log and "TypeError" in log, log)
        self.assertIn("Really delete?", self.act("click", ref=self.ref("Ask me")))
        self.fails("waits for an answer", "look")
        self.assertEqual(self.act("dialog", text="cancel"), "no\nNothing else changed in the page's text.")
        self.assertIn("Scrolled to", self.act("scroll"))
        for code, value in (("const a = await Promise.resolve(20); a + 1", "21"), ("innerWidth", "1280"), ("({a: [1, 'é;']})", '{\n "a": [\n  1,\n  "é;"\n ]\n}'), ("document.title // the end", "no"), ("let n = 0\nfor (const x of [1,2]) { n += x }\nn", "3"),
                            ("window.mine = 7;", "7"), ("mine", "7"), ("if (mine) { mine++ }", "(nothing)"), ("return mine", "8"), ("''", "(empty text)")):
            self.assertEqual(self.act("script", text=code), value, code)
        self.fails("nothere", "script", text="nothere()")
        self.fails("The script failed", "script", text="let let = (")
        self.assertIn("very bottom", self.act("look", find="very bottom"))
        self.fails("There is no [99999]", "click", ref=99999)

    def test_a_form(self):
        page = self.act("open", url="http://localhost:8000/")
        self.act("type", ref=self.ref("Your name", page), text="Zoë & co")
        self.act("type", ref=self.ref("Your name", page), text="!", add=True)
        self.assertIn('= "Zoë & co!"', self.act("look"))
        said = self.act("click", ref=self.ref("I agree", page))
        self.assertTrue("(on)" in said and len(said) < 400, said)  # only what changed
        self.assertIn('= "Germany"', self.act("select", ref=self.ref("land", page), text="germany"))
        self.fails("form such as 2026-01-31", "type", ref=self.ref("day", page), text="31 January")
        self.act("type", ref=self.ref("day", page), text="2026-01-31")
        self.act("type", ref=self.ref("Notes", page), text="two\nlines")
        self.act("click", ref=self.ref("Keys", page))
        self.act("press", key="Control+b")
        self.assertIn("b^ ArrowDown", self.act("press", key="ArrowDown"))
        sent = self.act("click", ref=self.ref("Send it", page))
        for piece in ("name=Zo%C3%AB", "agree=on", "land=de", "day=2026-01-31", "note=two%0D%0Alines"):
            self.assertIn(piece, sent)
        self.assertTrue(self.act("back").startswith("Shop"))
        self.act("type", ref=self.ref("Your name"), text="x", submit=True)
        self.assertIn("name=x", self.act("look"))

    def test_tabs_files_and_pictures(self):
        page = self.act("open", url="localhost:8000")
        new = self.act("click", ref=self.ref("Popup", page))
        self.assertTrue("This is a new tab" in new and "second page" in new, new)
        self.assertRegex(self.act("tabs"), r"1\. Shop & more, .*\n2\. \(in front\) Two")
        self.assertIn("Welcome", self.act("switch", tab=1))
        self.assertEqual(self.act("close", tab=2).count("\n"), 0)
        got = self.act("click", ref=self.ref("Get the file"))
        self.assertIn("Downloaded: /workspace/downloads/file.bin", got)
        self.assertEqual(self.out("cat /workspace/downloads/file.bin"), "DATA")
        self.assertIn("downloads/file (2).bin", self.act("click", ref=self.ref("Get the file")))
        began = time.time()
        self.assertIn("downloads/file (3).bin", self.act("open", url="localhost:8000/file.bin"))
        self.assertLess(time.time() - began, 6)
        self.out("echo -n CONTENT > /workspace/up.txt")
        self.assertIn("asks for a file", self.act("click", ref=self.ref("Choose a file")))
        self.assertIn("file: CONTENT", self.act("upload", path="up.txt") + self.act("look"))
        picture = self.act("screenshot")
        self.assertTrue(len(picture[1]["source"]["data"]) > 5000 and self.extra["image"].startswith("data:image/jpeg"))
        b = self.browsers.get(self.cid)
        b.fit((1000, 700))  # the panel you watch it in
        self.assertEqual(self.act("script", text="[innerWidth, innerHeight, outerWidth, outerHeight > innerHeight].join()"), "1000,700,1000,true")
        self.fails("take a new screenshot", "click", x=5, y=5)
        b.fit((400, 500))  # a narrow one gets a smaller picture, not a phone page
        self.assertEqual(self.act("script", text="innerWidth + 'x' + innerHeight"), "800x1000")
        self.assertIn("It is 400 x 700 now", self.act("resize", width=400, height=700))
        b.fit((900, 600))
        self.assertEqual(self.act("script", text="innerWidth"), "400")  # The model's choice stays, until it's given up
        self.assertIn("It is 900 x 600 now", self.act("resize"))
        b.fit((5000, 5000))
        self.assertEqual(self.act("script", text="innerWidth < screen.width && outerHeight < screen.height"), "true")
        self.act("screenshot")
        self.act("click", x=5, y=5)
        self.act("close")  # the last one leaves an empty page
        self.assertIn("about:blank", self.act("tabs"))
        self.assertIn("second page", self.act("open", url="localhost:8000/two"))

    def test_fonts_and_keys(self):
        self.out(r"""cat > /workspace/f.html <<'X'
<meta charset=utf-8><title>F</title><body><script>
const wide = (font, text) => { const c = document.createElement('canvas').getContext('2d'); c.font = '40px ' + font; return c.measureText(text).width; };
const same = (font) => Math.abs(wide(font, 'iiii') - wide(font, 'mmmm')) < 3;
document.write('<p>typewriter: ' + ['system-ui', 'sans-serif', 'Segoe UI', 'monospace'].map(same).join() + '</p><p id=keys>keys:</p>');
addEventListener('keydown', (e) => { if (e.key.length === 1) keys.textContent += e.key; });
</script>
X
cd /workspace && (python3 -m http.server 8111 >/dev/null 2>&1 &) ; sleep 1""")
        page = self.act("open", url="localhost:8111/f.html")
        self.assertIn("typewriter: false,false,false,true", page)
        self.assertIn("+ keys:hi 5!", self.act("type", text="hi 5!"))  # no field: the page gets the keys

    def test_what_changed(self):
        self.assertEqual(difference("a\n\n[1 textbox \"x\" (focus)]", "a\n[1 textbox \"x\"]"), "")
        self.assertEqual(difference("a\nb\nc", "a\nB\nc\nd"), "+ B\n+ d")
        self.assertEqual(difference("a\nb\nc", "a\nc"), "- b")
        self.assertEqual(difference("\n".join("line %d" % n for n in range(50)), "line 0").split("\n")[-1], "- and 44 more lines are gone")
        long = "x" * 1000
        self.assertEqual(difference(long + "[off]" + long, long + "[on]" + long), "+ ..." + "x" * 78 + "[on]" + "x" * 79 + "...")
        self.out("mkdir -p /workspace/w; { echo '<title>Long</title><button onclick=\"this.textContent=Date.now()\">Now</button><button onclick=\"document.body.innerHTML=123\">Clear</button>'; seq -f '<p>paragraph %g with some words</p>' 2000; } > /workspace/w/index.html; cd /workspace/w && (python3 -m http.server 8112 >/dev/null 2>&1 &); sleep 1")
        page = self.act("open", url="localhost:8112")
        self.assertTrue(5900 < len(page) < 6300 and "The page is longer" in page, len(page))
        self.assertLess(len(self.act("click", ref=self.ref("Now", page))), 150)
        self.assertLess(len(self.act("scroll")), 150)
        self.browsers.forget(self.cid)
        self.assertGreater(len(self.act("scroll")), 5900)  # after a summary the model gets the whole page once more
        cleared = self.act("click", ref=self.ref("Clear", page))
        self.assertTrue("+ 123" in cleared and len(cleared) < 700, cleared)

    def test_limits(self):
        self.act("open", url="localhost:8000")
        name = "qubane-%s-browser" % self.cid
        info = json.loads(docker("inspect", name))[0]
        self.assertTrue(info["HostConfig"]["ReadonlyRootfs"] and info["HostConfig"]["CapDrop"] == ["ALL"] and not info["Mounts"], info["Mounts"])
        self.assertEqual(self.out("pgrep -fa [r]emote-debugging; ls /proc | grep -c '^[0-9]' | awk '{print ($1<15)}'"), "1")  # The model's shell can't see it
        self.assertNotIn("juggler", self.out("cat /proc/net/unix"))
        self.fails("could not be opened", "open", url="http://192.168.1.1/")
        self.fails("Only http and https", "open", url="file:///etc/passwd")
        self.box.stop(self.cid)
        self.assertEqual(docker("ps", "-aq", "--filter", "name=" + name), "")
        self.out("python3 /workspace/site.py >/tmp/log 2>&1 & sleep 1")  # the chat's container is a new one now
        self.assertIn("Welcome", self.act("open", url="localhost:8000"))

    def test_taking_control(self):
        self.act("open", url="localhost:8000")
        b, result = self.browsers.get(self.cid), {}
        self.assertRaises(SandboxError, b.do, [{"t": "text", "text": "x"}])
        seen = []

        def watch():
            for m in b.watch():
                seen.append(m)
        threading.Thread(target=watch, daemon=True).start()
        time.sleep(1)
        self.assertTrue(any(m["type"] == "frame" for m in seen) and seen[0]["state"]["tabs"][0]["title"] == "Shop & more")
        b.take()
        t = threading.Thread(target=lambda: result.update(said=self.act("click", ref=1)))
        t.start()
        time.sleep(0.6)
        self.assertTrue(b.blocked and t.is_alive())
        n = len([m for m in seen if m["type"] == "frame"])
        at = b.evaluate(b.active, "(() => { const r = document.querySelector('input[name=name]').getBoundingClientRect(); return [r.x + 5, r.y + 5] })()")
        b.do([{"t": "move", "x": at[0], "y": at[1]}, {"t": "down", "x": at[0], "y": at[1], "held": 1}, {"t": "up", "x": at[0], "y": at[1]}] + [{"t": "key", "key": c, "code": "Key" + c.upper(), "v": ord(c.upper()), "text": c} for c in "hey"] + [{"t": "text", "text": "é"}])
        at = b.evaluate(b.active, "(() => { const r = document.querySelector('select').getBoundingClientRect(); return [r.x + 5, r.y + 5] })()")
        choice = b.do([{"t": "down", "x": at[0], "y": at[1], "held": 1}])["choose"]
        self.assertEqual([c["text"].strip() for c in choice["choices"]], ["France", "Germany"])
        b.do([{"t": "choose", "x": at[0], "y": at[1], "n": 1}])
        time.sleep(0.5)
        self.assertGreater(len([m for m in seen if m["type"] == "frame"]), n)
        self.assertTrue(t.is_alive())
        b.release()
        t.join(10)
        self.assertIn("has given it back now. Your action was not done", result["said"])
        self.assertTrue('= "heyé"' in result["said"] and '= "Germany"' in result["said"], result["said"])
        ref = self.ref("Second page")
        threading.Timer(0.35, b.take).start()  # after the click got through
        threading.Timer(1.5, b.release).start()
        said = self.act("click", ref=ref)
        self.assertTrue("Your action was done before that" in said and "second page" in said, said)
        b.take()  # in the middle of an action
        b.release()
        self.cancel.set()
        b.take()
        self.fails("Your action was not done", "look")
        self.cancel.clear()

    def soon(self, what, seconds=15):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, "it didn't happen")
            time.sleep(0.05)

    def test_no_key_stays_down(self):
        """Camoucat repeats a key that is down until it hears that it's up."""
        self.act("open", url="localhost:8000")
        b = self.browsers.get(self.cid)
        value = lambda: b.evaluate(b.active, "document.querySelector('input[name=name]').value")
        key = lambda c, **more: dict({"t": "key", "key": c, "code": "Key" + c.upper(), "v": ord(c.upper()), "text": c}, **more)

        def still(before):  # long enough for it to repeat
            time.sleep(1.5)
            now = value()
            time.sleep(1.5)
            self.assertEqual((now[:len(before)], value()), (before, now))
        at = b.evaluate(b.active, "(() => { const r = document.querySelector('input[name=name]').getBoundingClientRect(); return [r.x + 5, r.y + 5] })()")
        click = [{"t": "down", "x": at[0], "y": at[1], "held": 1}, {"t": "up", "x": at[0], "y": at[1]}]
        with self.subTest("the view isn't used any more"):
            b.take()
            b.do(click + [key("a"), {"t": "free"}])
            still("a")
        with self.subTest("given back"):
            b.do([key("b")])
            b.release()
            still("a")
        with self.subTest("what is on its way comes first"):
            b.take()
            b.do(click + [{"t": "key", "key": "a", "code": "KeyA", "v": 65, "m": 2}, {"t": "key", "key": "a", "code": "KeyA", "v": 65, "m": 2, "up": True}])
            t = threading.Thread(target=b.do, args=([{"t": "text", "text": c} for c in "漢字漢字漢字"] + [key("z")],))
            t.start()
            self.soon(lambda: b.down or value())
            b.release()
            t.join(5)
            still("漢字漢字漢字z")
        with self.subTest("taken in the middle of a key of the model's"):
            self.act("press", key="Control+a")
            real = b._key

            def slow(tab, kind, *args, **options):
                real(tab, kind, *args, **options)
                if kind == "keydown" and not b.human:
                    b.take()
            b._key = slow
            threading.Timer(2, b.release).start()
            self.act("press", key="q")
            b._key = real
            still("q")
        with self.subTest("the mouse"):
            b.evaluate(b.active, "addEventListener('mouseup', () => document.title = 'up')")
            b.take()
            b.do(click[:1])
            b.release()
            self.soon(lambda: b.evaluate(b.active, "document.title") == "up")

    def test_a_page_that_hangs(self):
        """Stop doesn't wait for it, and the model hears what helps."""
        self.out("""cat > /workspace/slow.py <<'X'
import http.server, time
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self): time.sleep(300)
http.server.ThreadingHTTPServer(("127.0.0.1", 8200), H).serve_forever()
X
python3 /workspace/slow.py >/dev/null 2>&1 & sleep 1""")
        self.act("open", url="localhost:8000/two")

        def stopped(action, **given):
            timer = threading.Timer(1.5, self.cancel.set)
            timer.start()
            began = time.time()
            self.fails("Stopped before it was done", action, **given)
            self.assertLess(time.time() - began, 3.5, action)
            self.cancel.clear()
        stopped("open", url="localhost:8200")
        stopped("script", text="await new Promise(() => {})")
        self.assertIn("second page", self.act("look"))  # those two don't hang
        self.act("script", text="setTimeout(() => { for (;;); }, 500); 1")
        time.sleep(1)
        stopped("look")
        stopped("script", text="1")
        stopped("open", url="localhost:8000/")
        for action, given in (("look", {}), ("open", {"url": "localhost:8000/"})):
            began = time.time()
            self.fails("Close its tab with the action close", action, **given)
            self.assertLess(time.time() - began, 25)
        self.act("close")
        self.assertIn("Welcome", self.act("open", url="localhost:8000/"))
        self.fails("The script didn't end within 30 seconds", "script", text="await new Promise(() => {})")

    def test_it_ends_with_qubane(self):
        self.act("open", url="localhost:8000")
        b = self.browsers.get(self.cid)
        b.take()
        waits = threading.Thread(target=self.fails, args=("was closed", "look"))
        waits.start()
        time.sleep(0.5)
        b.proc.stdin.close()  # what happens when Qubane is killed
        end = time.time() + 10
        while b.alive() and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(b.alive())
        waits.join(5)
        self.assertFalse(waits.is_alive())
        self.assertIn("second page", self.act("open", url="localhost:8000/two"))
