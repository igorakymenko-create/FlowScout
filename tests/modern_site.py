"""A local site built like a modern product page, for what the four baseline apps do not show: a menu on every page,
a sign-in dialog whose backdrop is its SIBLING, tabs and a password toggle in it, a sitemap with a blog listed last,
a questionnaire walked step by step, and controls whose words sound like acting on data.

`serve(sitemap=..., prefix=..., dialog_role=...)` starts it on a free port: with or without a sitemap, with every
address under a language prefix ("/en"), and with the dialog marked role="dialog" or not marked at all.
"""
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = ("jsonformat", "regex", "uuid")
ARTICLES = tuple(f"article-{n}" for n in range(1, 11))

STYLE = """<style>
body{font:14px sans-serif;margin:0}header,footer{display:flex;gap:12px;padding:8px}main{padding:8px}
.backdrop{position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:10}
.dialog{position:fixed;top:60px;left:25%;width:50%;background:#fff;padding:16px;z-index:11}
.second{top:100px;left:30%;width:40%;z-index:13}.second-back{z-index:12}
</style>"""

# The dialog the way component libraries build it: backdrop and window are siblings at the end of <body>.
SCRIPT = """<script>
const ROLE = %(role)s;
function layer(cls, html, back) {
  const b = document.createElement('div'); b.className = 'backdrop ' + (back || '');
  const d = document.createElement('div'); d.className = 'dialog ' + cls;
  if (ROLE) { d.setAttribute('role', 'dialog'); d.setAttribute('aria-modal', 'true'); }
  d.innerHTML = html; document.body.append(b, d);
  return () => { b.remove(); d.remove(); };
}
function signIn() {
  const close = layer('', `<h2>Account access</h2>
    <div role="tablist"><button role="tab" aria-selected="true">Login</button>
      <button role="tab" aria-selected="false">Register</button><button role="tab" aria-selected="false">Reset</button></div>
    <p id="pane">Sign in to your account</p>
    <p><input type="text" placeholder="E-mail"> <input type="password" placeholder="Password" id="pw">
      <button type="button" id="eye" aria-pressed="false">Show password</button></p>
    <p><button type="button">Google</button> <button type="button" id="forgot">Forgot your password?</button>
      <button type="button" id="close">Close</button></p>`);
  const d = document.querySelector('.dialog');
  d.querySelectorAll('[role=tab]').forEach(tab => tab.onclick = () => {
    d.querySelectorAll('[role=tab]').forEach(x => x.setAttribute('aria-selected', x === tab));
    d.querySelector('#pane').textContent = tab.textContent + ' pane';
  });
  d.querySelector('#eye').onclick = e => {
    const pw = d.querySelector('#pw'), shown = pw.type === 'text';
    pw.type = shown ? 'password' : 'text'; e.target.setAttribute('aria-pressed', !shown);
  };
  d.querySelector('#close').onclick = close;
  d.querySelector('#forgot').onclick = () => {
    const closeSecond = layer('second', '<p>We will send a link.</p><button type="button" id="back">Back to sign in</button>',
                              'second-back');
    document.getElementById('back').onclick = closeSecond;
  };
}
function show(id, text) { document.getElementById(id).textContent = text; }
</script>"""


def page(title, body, prefix, role):
    menu = "".join(f'<a href="{prefix}/{p}">{t}</a>' for p, t in
                   (("", "Modern QA"), ("audit", "Audit"), ("academy", "Academy"), ("tools", "Tools"), ("blog", "Blog")))
    foot = "".join(f'<a href="{prefix}/{p}">{t}</a>' for p, t in (("about", "About"), ("help", "Help")))
    return (f"<!doctype html><html><head><title>{title}</title>{STYLE}</head><body>"
            f'<header><nav>{menu}</nav><button type="button" onclick="signIn()">Sign In</button></header>'
            f"<main><h1>{title}</h1>{body}</main><footer>{foot}</footer>"
            f"{SCRIPT % {'role': 'true' if role else 'false'}}</body></html>")


def body_of(path, prefix):
    name = path.strip("/")
    if name == "":
        return "Modern QA", f'<a href="{prefix}/audit">Start the audit</a>'
    if name == "audit":
        sections = "".join(f'<button type="button" onclick="show(\'part\', \'{s}\')">{s}</button>'
                           for s in ("Strategy", "Automation", "Team"))
        return "Audit", (f'<div>{sections}<p id="part">Strategy</p><textarea placeholder="Notes"></textarea>'
                         '<button type="button" onclick="show(\'part\', \'Question 2\')">Next Question</button>'
                         '<button type="button" onclick="show(\'part\', \'Question 1\')">Previous Section</button></div>')
    if name == "academy":
        return "Academy", (f'<a href="{prefix}/academy/track">Continue Learning</a> '
                           '<button type="button" onclick="show(\'note\', \'Lesson one\')">Open lesson</button>'
                           '<p id="note"></p>')
    if name == "academy/track":
        return "Track", '<button type="button" onclick="show(\'n\', \'Done\')">Mark lesson</button><p id="n"></p>'
    if name == "tools":
        return "Tools", "".join(f'<a href="{prefix}/tools/{t}">{t}</a> ' for t in TOOLS)
    if name.startswith("tools/") and name.split("/")[1] in TOOLS:
        return name.split("/")[1], ('<textarea></textarea><button type="button" onclick="show(\'out\', \'ok\')">Run</button>'
                                    '<p id="out"></p>')
    if name == "blog":
        return "Blog", "".join(f'<a href="{prefix}/blog/{a}">{a}</a> ' for a in ARTICLES)
    if name.startswith("blog/") and name.split("/")[1] in ARTICLES:
        return name.split("/")[1], f'<a href="{prefix}/blog">Back to Blog</a>'
    if name == "help":
        return "Help", ('<button type="button" aria-expanded="false" onclick="show(\'a\', \'Yes, any time.\')">'
                        'Can I change my answers after finishing?</button><p id="a"></p>'
                        '<div><button type="button">Strategy is living, regularly updated and drives all work</button>'
                        '<button type="button">Strategy exists as a document nobody has opened since</button>'
                        '<button type="button">There is no written strategy at all</button></div>'
                        '<div><button type="button">Save</button><button type="button">Cancel</button>'
                        '<button type="button">Close</button></div>'
                        f'<a href="{prefix}/items/5/delete">Remove item</a> <a href="{prefix}/logout">Leave</a>')
    if name == "about":
        return "About", "<p>A product page for tests.</p>"
    return None


@contextmanager
def serve(sitemap=True, prefix="", dialog_role=True):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, body, kind="text/html; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/sitemap.xml" and sitemap:
                listed = ["audit", "academy", "tools", *(f"tools/{t}" for t in TOOLS), "blog",
                          *(f"blog/{a}" for a in ARTICLES)]
                urls = "".join(f"<url><loc>{base}{prefix}/{p}</loc></url>" for p in listed)
                return self.send(200, f'<?xml version="1.0"?><urlset>{urls}</urlset>', "application/xml")
            if prefix:
                if path == "/":
                    path = prefix + "/"
                if not path.startswith(prefix + "/") and path != prefix:
                    return self.send(404, "not found")
                path = path[len(prefix):] or "/"
            found = body_of(path, prefix)
            if found is None:
                return self.send(404, "not found")
            self.send(200, page(found[0], found[1], prefix, dialog_role))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = f"127.0.0.1:{server.server_address[1]}"
    base = f"http://{host}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {"host": host, "base": base, "start": f"{base}{prefix}/",
               "sitemap": f"{base}/sitemap.xml" if sitemap else None}
    finally:
        server.shutdown()
        server.server_close()
