#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OX Smart POS - one-shot patch script
====================================
Run from the project root (the folder that contains app.py), in Git Bash:

    python apply_patches.py --src ~/Downloads --dry-run     # preview, writes nothing
    python apply_patches.py --src ~/Downloads               # apply for real

What it does (every step is safe to re-run; already-applied patches are skipped):
  1. INSTALL  copies landing.html, login.html, settings.html, sw.js,
              _low_stock_split.html, low_stock_split.js from --src into the project
  2. BASE     templates/base.html : auto theme (light 6am-6pm, dark at night),
              instant-apply, font weight, extra fonts
  3. STYLE    static/css/style.css : new font families + boldness
  4. APP      app.py : font_weight allowed, default theme 'auto',
              developer credit locked to oxbee on the server, /update route position
  5. SERVICE  services/settings_service.py : read-only check (tells you what is missing)
  6. SHELL    www/index.html (offline shell) : auto theme + modern navy/violet look
  7. CHECK    python -m py_compile app.py

Backups of every changed file go to  _patch_backups/<timestamp>/ .
"""
import argparse
import datetime
import pathlib
import re
import shutil
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APPLIED, ALREADY, MISSING, INFO = "APPLIED", "ALREADY", "NOT FOUND", "INFO"
tally = {APPLIED: 0, ALREADY: 0, MISSING: 0, INFO: 0}


def say(status, where, msg):
    tally[status] = tally.get(status, 0) + 1
    print("  [%-9s] %s: %s" % (status, where, msg))


# ---------------------------------------------------------------------------
# Small helper that edits a text file in memory, then saves with a backup.
# Keeps the file's original line endings (CRLF / LF).
# ---------------------------------------------------------------------------
class Doc:
    def __init__(self, path, dry, backup_dir):
        self.path = pathlib.Path(path)
        self.dry = dry
        self.backup_dir = backup_dir
        raw = self.path.read_bytes().decode("utf-8")
        self.crlf = "\r\n" in raw
        self.text = raw.replace("\r\n", "\n")
        self.orig = self.text
        self.name = str(path).replace("\\", "/")

    def done(self, marker):
        return bool(marker) and marker in self.text

    def replace_once(self, label, old, new, marker):
        if self.done(marker):
            say(ALREADY, self.name, label)
            return
        if old not in self.text:
            say(MISSING, self.name, label + "  (anchor not found)")
            return
        self.text = self.text.replace(old, new, 1)
        say(APPLIED, self.name, label)

    def sub(self, label, pattern, repl, marker, flags=0, count=1):
        if self.done(marker):
            say(ALREADY, self.name, label)
            return
        rx = re.compile(pattern, flags)
        if not rx.search(self.text):
            say(MISSING, self.name, label + "  (pattern not found)")
            return
        fn = repl if callable(repl) else (lambda m, r=repl: r)
        self.text = rx.sub(fn, self.text, count=count)
        say(APPLIED, self.name, label)

    def insert_after(self, label, anchors, block, marker):
        if self.done(marker):
            say(ALREADY, self.name, label)
            return
        for a in anchors:
            if a in self.text:
                self.text = self.text.replace(a, a + block, 1)
                say(APPLIED, self.name, label)
                return
        say(MISSING, self.name, label + "  (anchor not found)")

    def insert_before(self, label, anchors, block, marker):
        if self.done(marker):
            say(ALREADY, self.name, label)
            return
        for a in anchors:
            if a in self.text:
                self.text = self.text.replace(a, block + a, 1)
                say(APPLIED, self.name, label)
                return
        say(MISSING, self.name, label + "  (anchor not found)")

    def append(self, label, block, marker):
        if self.done(marker):
            say(ALREADY, self.name, label)
            return
        if not self.text.endswith("\n"):
            self.text += "\n"
        self.text += block
        say(APPLIED, self.name, label)

    def save(self):
        if self.text == self.orig:
            return
        if self.dry:
            print("    (dry-run: %s not written)" % self.name)
            return
        rel = self.path.resolve().relative_to(pathlib.Path.cwd().resolve())
        dest = self.backup_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.path, dest)
        out = self.text.replace("\n", "\r\n") if self.crlf else self.text
        self.path.write_bytes(out.encode("utf-8"))


# ===========================================================================
#  PAYLOADS
# ===========================================================================

# ---- base.html -------------------------------------------------------------
BASE_HEAD = r'''

    <!-- OX_THEME_PATCH_V1: instant-apply of saved look + auto theme -->
    <script>
    (function () {
        try {
            var r = document.documentElement;
            var raw = localStorage.getItem('ox_app_settings');
            if (raw) {
                var s = JSON.parse(raw) || {};
                if (/^(light|dark|system|auto)$/.test(s.theme || '')) r.setAttribute('data-theme', s.theme);
                if (/^(regular|medium|bold)$/.test(s.font_weight || '')) r.setAttribute('data-font-weight', s.font_weight);
                if (/^(small|medium|large|xlarge)$/.test(s.font_size || '')) r.setAttribute('data-font-size', s.font_size);
                if (/^(system|humanist|serif|mono|rounded|inter|roboto|nunito|source|plex)$/.test(s.font_family || '')) r.setAttribute('data-font-family', s.font_family);
            }
        } catch (e) {}
    })();
    </script>
    <script>
    /* system = device light/dark. auto = phone clock (light 6am-6pm, dark at night). */
    (function () {
        var r = document.documentElement;
        var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
        window.oxResolveTheme = function (p) {
            if (p === 'system') return (mq && mq.matches) ? 'dark' : 'light';
            if (p === 'auto') { var h = new Date().getHours(); return (h >= 6 && h < 18) ? 'light' : 'dark'; }
            return p === 'dark' ? 'dark' : 'light';
        };
        var pref = r.getAttribute('data-theme') || 'auto';
        r.setAttribute('data-theme-pref', pref);
        r.setAttribute('data-theme', window.oxResolveTheme(pref));
        function refresh() {
            var p = r.getAttribute('data-theme-pref');
            if ((p === 'auto' || p === 'system') && window.applyAppTheme &&
                window.oxResolveTheme(p) !== r.getAttribute('data-theme')) window.applyAppTheme(p);
        }
        setInterval(refresh, 30000);
        document.addEventListener('visibilitychange', refresh);
        if (mq && mq.addEventListener) mq.addEventListener('change', refresh);
    })();
    </script>
'''

BASE_APPLY_THEME = r'''window.applyAppTheme = function (theme) {
            theme = theme || 'auto';
            document.documentElement.setAttribute('data-theme-pref', theme);
            var eff = window.oxResolveTheme ? window.oxResolveTheme(theme) : (theme === 'dark' ? 'dark' : 'light');
            document.documentElement.setAttribute('data-theme', eff);
            if (!document.body) return;
            document.body.classList.toggle('dark-theme', eff === 'dark');
            document.body.classList.toggle('light-theme', eff !== 'dark');
        };'''

BASE_BODY = r'''
<!-- OX_BODY_THEME_PATCH_V1 -->
<script>
(function () {
    try {
        document.body.classList.add(document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark-theme' : 'light-theme');
    } catch (e) {}
})();
</script>
'''

BASE_FONTS = (
    '    <link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700'
    '&family=Inter:wght@400;500;600;700&family=Nunito+Sans:wght@400;500;600;700'
    '&family=Roboto:wght@400;500;600;700&family=Source+Sans+3:wght@400;500;600;700'
    '&display=swap" rel="stylesheet" media="print" onload="this.media=\'all\'">\n'
)

# ---- style.css -------------------------------------------------------------
CSS_FONTS = r'''
/* ============================================================
   OX_FONT_PATCH_V1 - extra fonts + text boldness
   ============================================================ */
html[data-font-family="inter"]  { --app-font-family: "Inter", system-ui, sans-serif; }
html[data-font-family="roboto"] { --app-font-family: "Roboto", system-ui, sans-serif; }
html[data-font-family="nunito"] { --app-font-family: "Nunito Sans", system-ui, sans-serif; }
html[data-font-family="source"] { --app-font-family: "Source Sans 3", system-ui, sans-serif; }
html[data-font-family="plex"]   { --app-font-family: "IBM Plex Sans", system-ui, sans-serif; }
html[data-font-weight="medium"] body, html[data-font-weight="medium"] .font-normal { font-weight: 500; }
html[data-font-weight="bold"]   body, html[data-font-weight="bold"]   .font-normal { font-weight: 600; }
'''

# ---- app.py ----------------------------------------------------------------
APP_DEV_GATE = (
    "    # Developer credit: system admin (oxbee) only  [OX_DEV_GATE_V1]\n"
    "    if str(session.get('username') or '').lower() != 'oxbee':\n"
    "        data.pop('receipt_dev_name', None)\n"
    "        data.pop('receipt_dev_contact', None)\n"
)

UPDATE_ROUTE = (
    '@app.route("/update")\n'
    '@login_required\n'
    'def update_page():\n'
    '    return render_template("update.html")\n\n'
)

# ---- offline shell (www/index.html) ------------------------------------------
SHELL_EARLY = r'''
    <script id="ox-shell-early-theme">
    /* Apply the saved look before first paint. Default = auto (light 6am-6pm, dark at night). */
    (function () {
        var r = document.documentElement, s = {};
        try { s = JSON.parse(localStorage.getItem('ox_app_settings') || '{}') || {}; } catch (e) {}
        var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
        function valid(t) { return /^(auto|system|light|dark)$/.test(t || '') ? t : 'auto'; }
        window.oxResolveTheme = function (p) {
            if (p === 'system') return (mq && mq.matches) ? 'dark' : 'light';
            if (p === 'auto') { var h = new Date().getHours(); return (h >= 6 && h < 18) ? 'light' : 'dark'; }
            return p === 'dark' ? 'dark' : 'light';
        };
        var pref = valid(s.theme);
        r.setAttribute('data-theme-pref', pref);
        r.setAttribute('data-theme', window.oxResolveTheme(pref));
        if (/^(regular|medium|bold)$/.test(s.font_weight || '')) r.setAttribute('data-font-weight', s.font_weight);
        function refresh() {
            var p = r.getAttribute('data-theme-pref');
            if (p !== 'auto' && p !== 'system') return;
            if (typeof window.applyAppTheme === 'function') window.applyAppTheme(p);
            else r.setAttribute('data-theme', window.oxResolveTheme(p));
        }
        setInterval(refresh, 30000);
        document.addEventListener('visibilitychange', refresh);
        if (mq && mq.addEventListener) mq.addEventListener('change', refresh);
    })();
    </script>
'''

SHELL_APPLY_THEME = r'''window.applyAppTheme = function (theme) {
    theme = /^(auto|system|light|dark)$/.test(theme || '') ? theme : 'auto';
    document.documentElement.setAttribute('data-theme-pref', theme);
    var eff = window.oxResolveTheme ? window.oxResolveTheme(theme) : (theme === 'dark' ? 'dark' : 'light');
    document.documentElement.setAttribute('data-theme', eff);
    if (document.body) { document.body.classList.toggle('dark-theme', eff === 'dark'); document.body.classList.toggle('light-theme', eff !== 'dark'); }
};'''

SHELL_PREF_BOOT = r'''const theme = /^(auto|system|light|dark)$/.test(s.theme || '') ? s.theme : 'auto';
    document.documentElement.setAttribute('data-theme-pref', theme);
    document.documentElement.setAttribute('data-theme', window.oxResolveTheme(theme));'''

SHELL_PREF_CHANGED = r'''const theme = /^(auto|system|light|dark)$/.test(s.theme || '') ? s.theme : 'auto';
    window.applyAppTheme(theme);'''

SHELL_MARK = (
    'OX<svg viewBox="0 0 24 24" fill="none" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M3 4h2l2.4 10.2a2 2 0 0 0 2 1.5h7.4a2 2 0 0 0 1.9-1.4L20 8H6.2"/>'
    '<circle cx="10" cy="19.5" r="1.2"/><circle cx="17" cy="19.5" r="1.2"/></svg>'
)

SHELL_CSS = r'''
<style id="ox-shell-modern">
/* OX_SHELL_MODERN_V1 - navy / violet look, same palette as the web app */
:root {
    --bg:#0b1226; --bg-card:#131c38; --bg-hover:#1a2547; --border:#243056; --border-soft:#1b2748;
    --text:#e6ebff; --text-dim:#a5b1d4; --text-faint:#7685ad;
    --accent:#7c5cff; --accent-dim:#a78bfa; --indigo:#a5b4fc;
    --grad:linear-gradient(135deg,#5b4df0 0%,#7c5cff 100%);
}
html[data-theme="light"] {
    --bg:#eef2fb; --bg-card:#ffffff; --bg-hover:#f3f6fd; --border:#d5dcec; --border-soft:#e3e8f4;
    --text:#0f1b3d; --text-dim:#475569; --text-faint:#64748b;
    --accent:#5b4df0; --accent-dim:#7c5cff; --indigo:#4f46e5;
}
html[data-theme="light"] body { background: var(--bg) !important; color: var(--text) !important; }
html[data-theme="light"] .shell-topbar { background: var(--bg); }
html[data-theme="light"] .brand { color: var(--indigo); }

#landingView, #loginView {
    background:
        radial-gradient(60% 50% at 10% 0%, rgba(124,92,255,.22), transparent 70%),
        radial-gradient(55% 45% at 100% 100%, rgba(6,182,212,.18), transparent 70%),
        var(--bg);
}
.landing-box, .login-box { position: relative; overflow: hidden; border-radius: 24px; box-shadow: 0 28px 70px rgba(0,0,0,.45); }
html[data-theme="light"] .landing-box, html[data-theme="light"] .login-box { box-shadow: 0 28px 70px rgba(30,58,138,.16); }
.landing-box::before, .login-box::before { content:""; position:absolute; left:0; right:0; top:0; height:4px; background:linear-gradient(90deg,#5b4df0,#7c5cff,#06b6d4); }
.landing-box h1, .login-box h1 { color: var(--text); font-weight: 800; letter-spacing: -.4px; }
.landing-logo, .login-logo, .brand-icon {
    background: linear-gradient(135deg,#5b4df0 0%,#7c5cff 55%,#06b6d4 100%);
    box-shadow: 0 12px 28px rgba(91,77,240,.45);
}
.landing-logo, .login-logo { color:#fff; font-weight:900; letter-spacing:-1px; font-size:1.4rem; gap:2px; }
.landing-logo svg, .login-logo svg { width:.95rem; height:.95rem; margin-top:-.55rem; stroke:#fde68a; }
.landing-btn { background: var(--bg-hover); border-radius: 16px; }
.landing-btn:hover { border-color: var(--accent); box-shadow: 0 8px 20px rgba(0,0,0,.25); }
.landing-btn-offline { background: var(--grad) !important; border-color: transparent !important; color:#fff; box-shadow: 0 10px 24px rgba(91,77,240,.4); }
.landing-btn-offline .landing-btn-title, .landing-btn-offline .landing-btn-desc { color:#fff !important; }
.landing-btn-offline .landing-btn-icon { background: rgba(255,255,255,.2); }

.login-box button#loginBtn, .dash-filter .apply-btn, .btn-primary, .pending-modal-footer .btn-primary {
    background: var(--grad) !important; color:#fff !important; box-shadow: 0 8px 20px rgba(91,77,240,.4);
}
.login-box input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(124,92,255,.2); }
.menu-item.active { background: var(--grad); color:#fff; }
.cal-day.cal-selected { background: var(--grad) !important; color:#fff !important; }
.user-chip .user-icon { background: var(--grad); color:#fff; }
.toast { background: var(--grad); color:#fff; }
.notif-bell.active { background: rgba(124,92,255,.16); color: var(--accent); }
.notif-item.unread { background: rgba(124,92,255,.07); }
.notif-item.unread::before { background: var(--accent); }
.hu-action-btn, .notif-action-btn { background: rgba(124,92,255,.2); color:#c4b5fd; border-color: rgba(124,92,255,.45); }
</style>
'''


# ===========================================================================
#  STEPS
# ===========================================================================
INSTALL_MAP = [
    ("landing.html",          "templates/landing.html"),
    ("login.html",            "templates/login.html"),
    ("settings.html",         "templates/settings.html"),
    ("_low_stock_split.html", "templates/_low_stock_split.html"),
    ("low_stock_split.js",    "static/js/low_stock_split.js"),
    ("sw.js",                 "static/sw.js"),
]


def step_install(src, dry, backup_dir):
    print("\n[1/7] INSTALL new pages from %s" % src)
    if not src:
        say(INFO, "install", "no --src given, skipped (pass --src ~/Downloads to copy the new files)")
        return
    src = pathlib.Path(src).expanduser()
    if not src.is_dir():
        say(MISSING, "install", "folder not found: %s" % src)
        return
    for name, dest in INSTALL_MAP:
        f = src / name
        d = pathlib.Path(dest)
        if not f.exists():
            say(INFO, dest, "'%s' not in --src, skipped" % name)
            continue
        if d.exists() and d.read_bytes() == f.read_bytes():
            say(ALREADY, dest, "identical to %s" % name)
            continue
        if dry:
            say(APPLIED, dest, "would copy from %s (dry-run)" % f)
            continue
        if d.exists():
            b = backup_dir / d
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(d, b)
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, d)
        say(APPLIED, dest, "copied from %s" % f)


def step_base(dry, backup_dir):
    print("\n[2/7] BASE templates/base.html")
    p = pathlib.Path("templates/base.html")
    if not p.exists():
        say(MISSING, str(p), "file not found")
        return
    d = Doc(p, dry, backup_dir)
    d.sub("<html> default theme -> auto",
          r"""data-theme="\{\{ settings\.theme if settings else 'light' \}\}\"""",
          """data-theme="{{ settings.theme if settings else 'auto' }}\"""",
          "settings.theme if settings else 'auto'")
    d.replace_once("<html> data-font-weight attribute",
                   """data-font-family="{{ settings.font_family if settings else 'system' }}\"""",
                   """data-font-family="{{ settings.font_family if settings else 'system' }}\"
      data-font-weight="{{ settings.font_weight if settings and settings.font_weight else 'regular' }}\"""",
                   'data-font-weight="{{')
    d.sub("APP_SETTINGS theme default -> auto",
          r"""settings\.theme if settings else "light\"""",
          """settings.theme if settings else "auto\"""",
          'settings.theme if settings else "auto"')
    d.insert_after("instant-apply + theme resolver in <head>",
                   ["<title>{% block title %}OX Smart POS{% endblock %}</title>",
                    "<title>OX Smart POS</title>"],
                   BASE_HEAD, "OX_THEME_PATCH_V1")
    d.sub("applyAppTheme understands auto/system",
          r"window\.applyAppTheme = function \(theme\) \{.*?\n\s*\};",
          BASE_APPLY_THEME,
          "window.oxResolveTheme ? window.oxResolveTheme(theme)", flags=re.S)
    d.replace_once("first paint uses saved preference",
                   "window.applyAppTheme(window.APP_SETTINGS.theme);",
                   "window.applyAppTheme(document.documentElement.getAttribute('data-theme-pref') || window.APP_SETTINGS.theme);",
                   "getAttribute('data-theme-pref') || window.APP_SETTINGS.theme")
    d.insert_after("dark/light class on the very first frame", ["<body>"], BASE_BODY, "OX_BODY_THEME_PATCH_V1")
    d.insert_before("extra Google fonts", ['<link rel="manifest"'], BASE_FONTS, "family=Inter:wght@400")
    d.save()


def step_style(dry, backup_dir):
    print("\n[3/7] STYLE static/css/style.css")
    p = pathlib.Path("static/css/style.css")
    if not p.exists():
        say(MISSING, str(p), "file not found")
        return
    d = Doc(p, dry, backup_dir)
    d.append("font families + boldness", CSS_FONTS, "OX_FONT_PATCH_V1")
    d.save()


def step_app(dry, backup_dir):
    print("\n[4/7] APP app.py")
    p = pathlib.Path("app.py")
    if not p.exists():
        say(MISSING, str(p), "file not found - run this script from the project root")
        return False
    d = Doc(p, dry, backup_dir)

    # a) USER_FIELDS gets font_weight
    m = re.search(r"USER_FIELDS = \{([^}]*)\}", d.text)
    if not m:
        say(MISSING, "app.py", "USER_FIELDS not found")
    elif "font_weight" in m.group(1):
        say(ALREADY, "app.py", "USER_FIELDS has font_weight")
    else:
        new = "USER_FIELDS = {" + m.group(1).rstrip() + ", 'font_weight'}"
        d.text = d.text[:m.start()] + new + d.text[m.end():]
        say(APPLIED, "app.py", "USER_FIELDS += font_weight")

    # b) _default_settings: theme auto + font_weight
    m = re.search(r"def _default_settings\(\):.*?\n    \}\n", d.text, re.S)
    if not m:
        say(MISSING, "app.py", "_default_settings() not found")
    else:
        block = m.group(0)
        nb = block
        if "'theme': 'light'" in nb:
            nb = nb.replace("'theme': 'light'", "'theme': 'auto'", 1)
        if "font_weight" not in nb:
            nb = nb.replace("'font_family': 'system',", "'font_family': 'system',\n        'font_weight': 'regular',", 1)
        if nb == block:
            say(ALREADY, "app.py", "_default_settings already auto + font_weight")
        else:
            d.text = d.text.replace(block, nb, 1)
            say(APPLIED, "app.py", "_default_settings: theme auto + font_weight")

    # c) developer credit gate on the server
    d.sub("server-side lock of developer credit to oxbee",
          r"(    data = request\.json or \{\}\n)(    ok, keys, err = update_app_settings\(data\))",
          lambda mm: mm.group(1) + APP_DEV_GATE + mm.group(2),
          "OX_DEV_GATE_V1")

    # d) /update route must sit AFTER login_required is defined
    rx = re.compile(r'@app\.route\("/update"\)\s*\n@login_required\s*\ndef update_page\(\):\s*\n\s*return render_template\("update\.html"\)\s*\n')
    m = rx.search(d.text)
    lr = d.text.find("def login_required(")
    anchor = "# ===================== PROTECTED ROUTES ====================="
    if m and lr != -1 and m.start() < lr:
        d.text = d.text[:m.start()] + d.text[m.end():]
        if anchor in d.text:
            d.text = d.text.replace(anchor, anchor + "\n" + UPDATE_ROUTE.rstrip("\n") + "\n", 1)
            say(APPLIED, "app.py", "/update route moved below login_required")
        else:
            say(MISSING, "app.py", "/update was removed but PROTECTED ROUTES anchor not found - add the route manually")
    elif m:
        say(ALREADY, "app.py", "/update route is in a valid place")
    else:
        if anchor in d.text:
            d.text = d.text.replace(anchor, anchor + "\n" + UPDATE_ROUTE.rstrip("\n") + "\n", 1)
            say(APPLIED, "app.py", "/update route added")
        else:
            say(MISSING, "app.py", "/update route missing and anchor not found")
    d.save()
    return True


def step_service():
    print("\n[5/7] SERVICE services/settings_service.py (read-only check)")
    p = pathlib.Path("services/settings_service.py")
    if not p.exists():
        say(MISSING, str(p), "file not found")
        return
    t = p.read_text(encoding="utf-8", errors="replace")
    checks = [
        ("font_weight", "stores font_weight"),
        ("receipt_dev_name", "has receipt_dev_name column"),
        ("receipt_dev_contact", "has receipt_dev_contact column"),
        ("'auto'", "accepts theme 'auto'"),
    ]
    for needle, label in checks:
        if needle in t or needle.replace("'", '"') in t:
            say(ALREADY, "settings_service.py", label)
        else:
            say(MISSING, "settings_service.py", label + "  -> needs a manual change (send me this file)")
    hits = [ln.strip() for ln in t.splitlines() if "theme" in ln.lower()][:8]
    if hits:
        print("    lines mentioning theme (for reference):")
        for h in hits:
            print("      " + h[:110])


def step_shell(shell_path, dry, backup_dir):
    print("\n[6/7] SHELL %s" % shell_path)
    p = pathlib.Path(shell_path)
    if not p.exists():
        say(MISSING, str(p), "offline shell not found (use --shell PATH, or --skip-shell)")
        return
    d = Doc(p, dry, backup_dir)
    d.insert_after("early theme script (before first paint)",
                   ["<title>OX Smart POS</title>"], SHELL_EARLY, "ox-shell-early-theme")
    d.sub("applyAppTheme understands auto/system",
          r"window\.applyAppTheme = function \(theme\) \{.*?\n\};",
          SHELL_APPLY_THEME,
          "window.oxResolveTheme ? window.oxResolveTheme(theme)", flags=re.S)
    d.sub("saved / server theme kept as a preference (2 places)",
          r"const theme = \(s\.theme === 'light'\) \? 'light' : 'dark';\s*document\.documentElement\.setAttribute\('data-theme', theme\);",
          SHELL_PREF_BOOT,
          "setAttribute('data-theme', window.oxResolveTheme(theme))", count=0)
    d.sub("settings-changed handler keeps the preference",
          r"const theme = \(s\.theme === 'light'\) \? 'light' : 'dark';\s*window\.applyAppTheme\(theme\);",
          SHELL_PREF_CHANGED,
          ": 'auto';\n    window.applyAppTheme(theme);")
    d.replace_once("landing logo -> OX mark",
                   '<div class="landing-logo">\U0001F9FE</div>',
                   '<div class="landing-logo">' + SHELL_MARK + '</div>',
                   '<div class="landing-logo">OX')
    d.replace_once("login logo -> OX mark",
                   '<div class="login-logo">\U0001F9FE</div>',
                   '<div class="login-logo">' + SHELL_MARK + '</div>',
                   '<div class="login-logo">OX')
    d.replace_once("login hint: remove duplicated sentence",
                   'data-i18n="shell.login.hint">First sign-in requires internet.<br>After that, the app works offline.</div>',
                   'data-i18n="shell.login.hint">First sign-in requires internet. After that, the app works offline.</div>',
                   'internet. After that, the app works offline.</div>')
    d.insert_before("modern navy/violet look (CSS)", ["</head>"], SHELL_CSS, "OX_SHELL_MODERN_V1")
    d.save()


def step_check(dry):
    print("\n[7/7] CHECK python -m py_compile app.py")
    if dry:
        say(INFO, "app.py", "skipped in dry-run")
        return
    r = subprocess.run([sys.executable, "-m", "py_compile", "app.py"], capture_output=True, text=True)
    if r.returncode == 0:
        say(ALREADY, "app.py", "compiles OK")
    else:
        say(MISSING, "app.py", "SYNTAX PROBLEM after patching:\n" + (r.stderr or r.stdout))


def main():
    ap = argparse.ArgumentParser(description="Apply all OX Smart POS patches")
    ap.add_argument("--src", help="folder with the downloaded files (landing.html, login.html, settings.html, sw.js, ...)")
    ap.add_argument("--shell", default="www/index.html", help="path of the offline shell (default www/index.html)")
    ap.add_argument("--skip-shell", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    a = ap.parse_args()

    if not pathlib.Path("app.py").exists() or not pathlib.Path("templates").is_dir():
        print("Run this from the project root (the folder that contains app.py and templates/).")
        sys.exit(1)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = pathlib.Path("_patch_backups") / stamp
    print("OX Smart POS patcher%s   (backups -> %s)" % ("  [DRY RUN]" if a.dry_run else "", backup_dir))

    step_install(a.src, a.dry_run, backup_dir)
    step_base(a.dry_run, backup_dir)
    step_style(a.dry_run, backup_dir)
    step_app(a.dry_run, backup_dir)
    step_service()
    if a.skip_shell:
        print("\n[6/7] SHELL skipped")
    else:
        step_shell(a.shell, a.dry_run, backup_dir)
    step_check(a.dry_run)

    print("\n" + "=" * 60)
    print("applied: %d   already done: %d   not found / needs you: %d" %
          (tally[APPLIED], tally[ALREADY], tally[MISSING]))
    if tally[MISSING]:
        print("Lines marked NOT FOUND need a look (see messages above).")
    if not a.dry_run and tally[APPLIED]:
        print("Backups are in %s  (and git can undo everything: git checkout -- .)" % backup_dir)
    print("Next: restart the app, then use 'Refresh System' once in the browser.")


if __name__ == "__main__":
    main()