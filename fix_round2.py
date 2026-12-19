#!/usr/bin/env python3
"""Run once from the project root: python fix_round2.py  (safe to run again)."""
import re
from pathlib import Path

def load(p):
    raw = Path(p).read_bytes().decode("utf-8")
    return raw.replace("\r\n", "\n"), "\r\n" in raw
def save(p, s, crlf):
    Path(p).write_bytes((s.replace("\n", "\r\n") if crlf else s).encode("utf-8"))
def done(name, changed):
    print(("FIXED    " if changed else "SKIPPED  ") + name)

# 1. stray ". -->": move the theme script out of the HTML comment
p = "templates/base.html"; s, c = load(p); o = s
m = re.search(r"(near the end of <body>)\n(<!-- OX_BODY_THEME_PATCH_V1 -->\n<script>.*?</script>\n)(\. -->)", s, re.S)
if m:
    s = s[:m.start()] + m.group(1) + m.group(3) + s[m.end():]
    s = s.replace("</head>\n<body>\n", "</head>\n<body>\n" + m.group(2), 1)
save(p, s, c); done("base.html stray comment", s != o)

# 2. sync 500: SQLite returns dates as text, which has no .isoformat()
p = "app.py"; s, c = load(p); o = s
a = s.index("def api_sync_all():"); b = s.index("# ===================== IMPORT ENDPOINTS", a)
body = re.sub(r"(r\[\d+\])\.isoformat\(\) if \1 else None", r"_iso(\1)", s[a:b])
body = re.sub(r"float\((r\[\d+\])\)(?! if)", r"float(\1 or 0)", body)
body = re.sub(r"int\(r\[6\]\)", "int(r[6] or 0)", body)
s = s[:a] + body + s[b:]
if "def _iso(" not in s:
    helper = ("def _iso(v):\n    if not v:\n        return None\n"
              "    return v.isoformat() if hasattr(v, 'isoformat') else str(v).replace(' ', 'T', 1)\n\n")
    i = s.index("@app.route('/api/sync/all'")
    s = s[:i] + helper + s[i:]
save(p, s, c); done("app.py /api/sync/all", s != o)

# 3. remove the AI assistant from the offline shell (calculator stays)
p = "www/index.html"; s, c = load(p); o = s
s = re.sub(r'<div id="ai-assistant-btn".*?(?=<div id="calc-modal")', "", s, flags=re.S)
s = re.sub(r"// --- SMART AI ENGINE.*?(?=</script>)", "", s, flags=re.S)
s = re.sub(r"<!-- =+ -->\n<!-- AI_CHAT_DRAG_V1.*?</script>\n", "", s, flags=re.S)
s = re.sub(r"\n[ \t]*makeDraggable\(document\.getElementById\('ai-assistant-btn'\)[^\n]*", "", s)
s = re.sub(r"\n[ \t]*[#.]ai-[^{}\n]*\{[^{}]*\}", "", s)
save(p, s, c); done("www/index.html AI removed", s != o)

# 4. All Time card on the web dashboard
p = "templates/dashboard.html"; s, c = load(p); o = s
if "allTimeCard" not in s:
    card = '''    <div class="stat-card stat-purple span-2" id="allTimeCard" role="button" tabindex="0" aria-pressed="false" style="cursor:pointer">
        <div class="stat-icon"><i class="fas fa-infinity"></i></div>
        <div>
            <div class="stat-label">View</div>
            <div id="allTimeValue" class="stat-value">All Time</div>
            <div id="allTimeHint" class="stat-hint">Tap to show all data</div>
        </div>
    </div>
'''
    s, n1 = re.subn(r'(<div class="stat-card stat-red span-2">.*?\n    </div>\n)', lambda m: m.group(1) + card, s, count=1, flags=re.S)
    s = s.replace("repeat(5, 1fr); }", "repeat(6, 1fr); }", 1)
    s, n2 = re.subn(r"\n([ \t]*)function getDateTimeRange\(\) \{", lambda m: f"""
{m[1]}let allTime = false;
{m[1]}function setAllTime(on) {{
{m[1]}    allTime = on;
{m[1]}    document.getElementById('allTimeValue').textContent = on ? 'Normal' : 'All Time';
{m[1]}    document.getElementById('allTimeHint').textContent = on ? 'Showing all time. Tap to go back' : 'Tap to show all data';
{m[1]}    document.getElementById('allTimeCard').setAttribute('aria-pressed', String(on));
{m[1]}    document.querySelectorAll('.stat-blue .stat-hint, .stat-cyan .stat-hint').forEach(el => el.textContent = on ? 'All time' : 'Selected period');
{m[1]}}}
{m[1]}function toggleAllTime() {{ setAllTime(!allTime); loadDashboard(); }}
{m[1]}const atCard = document.getElementById('allTimeCard');
{m[1]}atCard.addEventListener('click', toggleAllTime);
{m[1]}atCard.addEventListener('keydown', e => {{ if (e.key === 'Enter' || e.key === ' ') {{ e.preventDefault(); toggleAllTime(); }} }});

{m[1]}function getDateTimeRange() {{
{m[1]}    if (allTime) return {{ start_datetime: '2000-01-01 00:00:00', end_datetime: '2999-12-31 23:59:59' }};""", s, count=1)
    # picking a date or applying a filter returns to normal mode
    s = s.replace("startDate = newDate; endDate = newDate;", "setAllTime(false); startDate = newDate; endDate = newDate;")
    s = s.replace("startDate = today; endDate = today;\n", "setAllTime(false); startDate = today; endDate = today;\n", 1)
    s = s.replace("startDate = start || null;", "setAllTime(false);\n            startDate = start || null;")
    if not (n1 and n2):
        s = o; print("NOT FOUND dashboard anchors")
save(p, s, c); done("dashboard.html All Time card", s != o)