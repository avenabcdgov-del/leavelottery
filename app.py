"""Republic of Avena - Citizenship Renunciation Lottery (Phase 1). Single file: Flask + SQLite.

Run:  pip install flask  &&  python app.py   (http://127.0.0.1:5000)
First run creates avena.db, secret.key and admin/president accounts (random passwords printed once;
or set AVENA_ADMIN_PW / AVENA_PRESIDENT_PW). Citizens sign up at /signup. Use AVENA_HTTPS=1 behind HTTPS.
Admin: create cycle -> set weights -> close registration -> record 3+ witnesses -> /wheel -> President reviews.
"""
import calendar, json, math, os, random, re, secrets, sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from jinja2 import DictLoader
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get('AVENA_DB', os.path.join(HERE, 'avena.db'))
FMT = '%Y-%m-%dT%H:%M:%SZ'
REMOVE = dict(death='Death', loss_of_citizenship='Loss of citizenship', proven_fraud='Proven fraud')
DENY = dict(fraud='Fraud', identity_error='Identity error', ineligibility='Ineligibility')
REDRAW = dict(death='Death', proven_fraud='Proven fraud', software_malfunction='Software malfunction',
              identity_fraud='Identity fraud', loss_of_eligibility='Loss of eligibility')
LABEL = dict(none='No cycle scheduled', open='Registration open', closed='Registration closed - list locked',
             drawn='Drawing held - awaiting Presidential review', complete='Complete - approved by the President',
             denied='Denied by the President - redraw required')


def now(): return datetime.now(timezone.utc)
def iso(d): return d.strftime(FMT)
def parse(s): return datetime.strptime(s, FMT).replace(tzinfo=timezone.utc)
def pdate(s):
    try: return datetime.strptime(s, '%Y-%m-%dT%H:%M').replace(tzinfo=timezone.utc)
    except (TypeError, ValueError): return None
def minus_months(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12); m += 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))
def clean(s, lo, hi):
    s = ' '.join((s or '').split()); return s if lo <= len(s) <= hi else None


def star(cx, cy, R):
    return ' '.join(f'{cx + (R if i % 2 == 0 else R * .382) * math.cos(-math.pi / 2 + i * math.pi / 5):.1f},'
                    f'{cy + (R if i % 2 == 0 else R * .382) * math.sin(-math.pi / 2 + i * math.pi / 5):.1f}' for i in range(10))
FLAG = Markup('<svg class="flag" viewBox="0 0 300 200" role="img" aria-label="Flag of the Republic of Avena">'
              '<rect width="300" height="67" fill="#c8102e"/><rect y="67" width="300" height="66" fill="#007a3d"/>'
              '<rect y="133" width="300" height="67" fill="#0a3a8c"/><rect x="233" width="67" height="67" fill="#fff"/>'
              f'<polygon points="{star(266.5, 33.5, 24)}" fill="#000"/></svg>')

# ---------------------------------------------------------------- templates
T = {}

T['base.html'] = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="csrf" content="{{ token }}">
<title>{% block title %}Republic of Avena{% endblock %} | Citizenship Renunciation Lottery</title>
<link rel="stylesheet" href="{{ url_for('css') }}"></head>
<body class="{% block bodycls %}{% endblock %}">
<div class="tri"><i></i><i></i><i></i></div>
<header class="top"><a class="brand" href="/">{{ FLAG }}<span><b>Republic of Avena</b><small>Citizenship Renunciation Lottery</small></span></a>
<nav><a href="/">Home</a><a href="/register">Register</a><a href="/list">Public list</a><a href="/wheel">Wheel</a><a href="/results">Results</a>
{% if user and user.role == 'admin' %}<a href="/admin">Admin</a>{% endif %}{% if user and user.role == 'president' %}<a href="/president">President</a>{% endif %}
{% if user %}<span class="who">{{ user.username }} ({{ user.role }})</span><form method="post" action="/logout">{{ csrf() }}<button class="link">Log out</button></form>
{% else %}<a href="/login">Log in</a>{% endif %}</nav></header>
{% for cat, m in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}" role="status">{{ m }}</div>{% endfor %}
<main>{% block body %}{% endblock %}</main>
<footer>Republic of Avena &middot; Selection is not renunciation: every outcome requires Presidential approval. All times UTC.</footer>
<script>(function(){var els=document.querySelectorAll('[data-t]');function p(n){return String(n).padStart(2,'0')}
function tick(){var now=Date.now();els.forEach(function(e){var s=Math.floor((Date.parse(e.dataset.t)-now)/1000);
if(s<=0){e.textContent=e.dataset.done||'Reached';return}var d=Math.floor(s/86400);s%=86400;
e.textContent=d+'d '+p(Math.floor(s/3600))+'h '+p(Math.floor(s%3600/60))+'m '+p(s%60)+'s'})}
tick();setInterval(tick,1000)})();</script></body></html>"""

T['msg.html'] = """{% extends 'base.html' %}{% block body %}<section class="card"><h1>{{ e.code }} &middot; {{ e.name }}</h1><p>{{ e.description }}</p><p><a class="btn" href="/">Home</a></p></section>{% endblock %}"""

T['home.html'] = """{% extends 'base.html' %}{% block body %}
<section class="hero">{{ FLAG }}<div><h1>Citizenship Renunciation Lottery</h1>
<p>Once every five years, one registered citizen of the Republic of Avena is chosen by weighted lot and becomes <b>eligible to request</b> renunciation of Avenan citizenship. Selection is not renunciation: the President must approve it.</p></div></section>
<section class="card"><h2>{{ c.name if c else 'Current cycle' }}</h2><p class="status s-{{ st }}">{{ LABEL[st] }}</p>
{% if c %}<div class="grid2">
<div class="fact"><span>Registration deadline</span><b>{{ c.deadline|fmt }}</b>
{% if st == 'open' %}<span class="cd" data-t="{{ c.deadline }}" data-done="Closing now">&hellip;</span>{% else %}<span class="muted">Registration closed</span>{% endif %}</div>
<div class="fact"><span>Drawing date</span><b>{{ c.drawing|fmt }}</b>
{% if st in ('open', 'closed') %}<span class="cd" data-t="{{ c.drawing }}" data-done="Drawing date reached">&hellip;</span>{% else %}<span class="muted">Drawing held</span>{% endif %}</div></div>
<p class="muted">{{ n }} registered citizen{{ '' if n == 1 else 's' }}.</p>
<p><a class="btn" href="/register">Register</a> <a class="btn alt" href="/list">Public list</a> <a class="btn alt" href="/wheel">The wheel</a> <a class="btn alt" href="/results">Results</a></p>
{% else %}<p>No cycle has been scheduled yet.</p>{% endif %}</section>
<section class="card"><h2>The rules</h2><ul>
<li>Registration closes at least six months before the drawing; after that the list and weights are locked.</li>
<li>Each registrant's share of the wheel comes from a published occupation-weight table.</li>
<li>The draw is run by the server with weighted random selection, in the presence of at least three recorded witnesses. The wheel animation is for show.</li>
<li>The President reviews the outcome and may deny it only for fraud, identity error or ineligibility, with a written reason.</li>
<li>Every action is logged. Records are never deleted.</li></ul></section>{% endblock %}"""

T['login.html'] = """{% extends 'base.html' %}{% block title %}Log in{% endblock %}{% block body %}
<form class="card form narrow" method="post"><h1>Log in</h1>{{ csrf() }}
<label>Username<input name="username" required maxlength="32" autocomplete="username"></label>
<label>Password<input name="password" type="password" required autocomplete="current-password"></label>
<button class="btn">Log in</button><p class="muted">Citizen without an account? <a href="/signup">Create one</a>.</p></form>{% endblock %}"""

T['signup.html'] = """{% extends 'base.html' %}{% block title %}Citizen account{% endblock %}{% block body %}
<form class="card form narrow" method="post"><h1>Create citizen account</h1>{{ csrf() }}
<label>Username<input name="username" required minlength="3" maxlength="32" autocomplete="username"></label>
<label>Password (10+ characters)<input name="password" type="password" required minlength="10" autocomplete="new-password"></label>
<label>Confirm password<input name="confirm" type="password" required minlength="10" autocomplete="new-password"></label>
<button class="btn">Create account</button></form>{% endblock %}"""

T['register.html'] = """{% extends 'base.html' %}{% block title %}Register{% endblock %}{% block body %}<h1>Registration</h1>
{% if not c %}<div class="card"><p>No cycle has been scheduled.</p></div>
{% elif not user %}<div class="card"><p>Log in with a citizen account to register.</p><a class="btn" href="/login?next=/register">Log in</a> <a class="btn alt" href="/signup">Create citizen account</a></div>
{% elif user.role != 'citizen' %}<div class="card"><p>Only citizen accounts can register.</p></div>
{% elif mine %}<div class="card"><h2>Your registration</h2><p><b>{{ mine.name }}</b> &middot; {{ mine.occupation }}</p>
<p class="status s-{{ 'open' if mine.status == 'active' else 'closed' }}">{{ mine.status|capitalize }}</p>
{% if mine.status == 'active' and st == 'open' %}<form method="post" action="/withdraw" onsubmit="return confirm('Withdraw your registration? You cannot register again in this cycle.')">{{ csrf() }}<button class="btn danger">Withdraw registration</button></form>
<p class="muted">Withdrawal is allowed only before the deadline and cannot be undone.</p>
{% elif mine.status == 'active' %}<p class="muted">Registration is closed; withdrawal is no longer possible.</p>{% endif %}</div>
{% elif st == 'open' %}<form class="card form" method="post" action="/register">{{ csrf() }}
<p>Cycle: <b>{{ c.name }}</b> &middot; closes {{ c.deadline|fmt }}</p>
<label>Full name<input name="name" required minlength="2" maxlength="100" autocomplete="name"></label>
<label>Occupation<input name="occupation" list="occ" required maxlength="80"></label>
<datalist id="occ">{% for o in occs %}<option value="{{ o }}">{% endfor %}</datalist>
<label class="check"><input type="checkbox" name="consent" required><span>I consent to enter this lottery. I understand that if selected I may become eligible to request renunciation of Avenan citizenship, subject to the President's approval, and that my name, occupation and share of the wheel are published.</span></label>
<button class="btn">Register</button><p class="muted">One registration per citizen per cycle.</p></form>
{% else %}<div class="card"><p>Registration for {{ c.name }} is closed.</p></div>{% endif %}{% endblock %}"""

T['list.html'] = """{% extends 'base.html' %}{% block title %}Public list{% endblock %}{% block body %}<h1>Public list of registrants</h1>
{% if not c %}<div class="card"><p>No cycle has been scheduled.</p></div>{% else %}
<p class="status s-{{ st }}">{{ LABEL[st] }}</p>
<div class="card tw"><table><thead><tr><th>#</th><th>Name</th><th>Occupation</th><th class="num">Weight (% of wheel)</th><th>Status</th></tr></thead><tbody>
{% for r in regs %}<tr class="{{ '' if r.status == 'active' else 'dim' }}"><td>{{ r.id }}</td><td>{{ r.name }}</td><td>{{ r.occupation }}</td>
<td class="num">{% if r.id in pct %}{{ '%.2f'|format(pct[r.id]) }}%{% elif r.status == 'active' and r.id in excl %}Excluded (redraw){% elif r.status == 'active' %}No weight set{% else %}&ndash;{% endif %}</td>
<td>{{ r.status|capitalize }}</td></tr>{% else %}<tr><td colspan="5" class="muted">No registrants yet.</td></tr>{% endfor %}</tbody></table></div>
<p class="muted">{{ 'The list and weights are locked.' if st != 'open' else 'Shares change as citizens register or withdraw; the list locks when registration closes.' }}</p>{% endif %}{% endblock %}"""

T['wheel.html'] = """{% extends 'base.html' %}{% block title %}The wheel{% endblock %}{% block bodycls %}fs{% endblock %}{% block body %}
<div id="wrap"><canvas id="wheel" aria-label="Weighted wheel"></canvas><div id="pointer"></div></div>
<div id="panel"><div id="msg">Loading&hellip;</div>{% if user and user.role == 'admin' %}<button id="spin" class="btn" hidden>Spin the wheel (final: runs once)</button>{% endif %}</div>
<script>
var C=document.getElementById('wheel'),X=C.getContext('2d'),wrap=document.getElementById('wrap'),msg=document.getElementById('msg'),btn=document.getElementById('spin');
var S=[],rot=0,COL=['#c8102e','#007a3d','#0a3a8c'],TAU=Math.PI*2;
function fit(){var r=wrap.parentElement.getBoundingClientRect(),d=Math.max(180,Math.min(r.width,r.height)-30),k=window.devicePixelRatio||1;
wrap.style.width=wrap.style.height=d+'px';C.style.width=C.style.height='100%';C.width=C.height=Math.round(d*k);draw()}
function draw(){var k=C.width,R=k/2-4,n=S.length;X.clearRect(0,0,k,k);X.save();X.translate(k/2,k/2);X.rotate(rot);
if(!n){X.beginPath();X.arc(0,0,R,0,TAU);X.fillStyle='#394a6a';X.fill()}
var a=-Math.PI/2;S.forEach(function(s,i){var w=s.pct/100*TAU;X.beginPath();X.moveTo(0,0);X.arc(0,0,R,a,a+w);X.closePath();
X.fillStyle=(i==n-1&&n>1&&i%3==0)?'#5b6678':COL[i%3];X.fill();if(n>1){X.strokeStyle='#fff';X.lineWidth=2;X.stroke()}
if(R*w>16){X.save();X.rotate(a+w/2);X.fillStyle='#fff';X.textAlign='right';X.textBaseline='middle';
var fs=Math.max(9,Math.min(R*.07,R*w*.4));X.font=fs+'px system-ui,sans-serif';var t=s.name;while(t.length>3&&X.measureText(t).width>R*.78)t=t.slice(0,-2);
X.fillText(t,R-R*.05,0);X.restore()}a+=w});
X.restore();X.beginPath();X.arc(k/2,k/2,k*.035,0,TAU);X.fillStyle='#fff';X.fill()}
function center(i){var b=0;for(var j=0;j<i;j++)b+=S[j].pct;return (b+S[i].pct/2)/100*TAU}
function done(d){msg.innerHTML='';var b=document.createElement('b');b.textContent='Selected: '+S[d.winner].name+' ('+S[d.winner].occupation+')';msg.appendChild(b);
msg.appendChild(document.createElement('br'));msg.appendChild(document.createTextNode('Drawn '+d.drawn_at.replace('T',' ').slice(0,16)+' UTC. Awaiting Presidential review.'));
var a=document.createElement('a');a.href='/results';a.textContent=' See results';msg.appendChild(a)}
function spin(d){S=d.slices;var w=S[d.winner],jit=(Math.random()-.5)*.7*w.pct/100*TAU,target=TAU*(6+Math.floor(Math.random()*3))-center(d.winner)+jit,t0=performance.now(),D=9000;
msg.textContent='Spinning\\u2026';(function f(t){var p=Math.min(1,(t-t0)/D);rot=target*(1-Math.pow(1-p,4));draw();if(p<1)requestAnimationFrame(f);else done(d)})(t0)}
function load(){fetch('/api/wheel').then(function(r){return r.json()}).then(function(d){S=d.slices;
if(d.drawn){rot=-center(d.winner);draw();done(d);return}
rot=0;draw();if(!S.length){msg.textContent='No registrants on the wheel yet.'}
else if(d.blockers&&d.blockers.length){msg.textContent='The draw cannot run yet: '+d.blockers.join(' ')}
else msg.textContent='Ready. The Admin runs the draw; the winner is chosen by the server and the spin is only for show.';
if(btn){btn.hidden=!d.can_run}})}
if(btn)btn.onclick=function(){btn.disabled=true;fetch('/api/draw',{method:'POST',headers:{'X-CSRF':document.querySelector('meta[name=csrf]').content}})
.then(function(r){return r.json().then(function(j){return[r.ok,j]})}).then(function(a){if(!a[0]){msg.textContent=a[1].error||'Draw failed.';btn.disabled=false;return}btn.hidden=true;spin(a[1])})
.catch(function(){msg.textContent='Draw failed. Reload to check the state.'})};
addEventListener('resize',fit);fit();load();
</script>{% endblock %}"""

T['results.html'] = """{% extends 'base.html' %}{% block title %}Results{% endblock %}{% block body %}<h1>Results</h1>
{% if not c %}<div class="card"><p>No cycle has been scheduled.</p></div>{% else %}
<p class="status s-{{ st }}">{{ LABEL[st] }}</p>
{% if d %}<section class="card"><h2>{{ c.name }} &middot; selected citizen</h2>
<p class="winner">{{ winner.name }}</p><p>{{ winner.occupation }}</p>
<dl class="kv"><dt>Time of drawing</dt><dd>{{ d.drawn_at|fmt }} (draw #{{ d.attempt }})</dd>
<dt>Presidential review</dt><dd>{% if d.status == 'pending' %}Awaiting review{% elif d.status == 'approved' %}Approved{% else %}Denied - ground: {{ DENY[rev.category] }}{% endif %}</dd>
<dt>Witnesses</dt><dd>{% for w in wit %}{{ w.name }} ({{ w.title }}){{ ', ' if not loop.last }}{% endfor %}</dd>
<dt>Method</dt><dd>Server-side weighted random selection (random value {{ '%.6f'|format(d.roll) }} of total weight {{ '%g'|format(d.total) }}).</dd></dl>
<p class="muted">Selection makes this citizen eligible to request renunciation. It is not renunciation; the President must approve it.</p></section>
{% else %}<div class="card"><p>The drawing has not been held{% if voided %} (the previous draw was voided and a redraw is pending){% endif %}.</p></div>{% endif %}
{% if voided %}<section class="card"><h2>Voided draws</h2><ul>{% for v in voided %}<li>Draw #{{ v.attempt }} ({{ v.drawn_at|fmt }}) voided - {{ REDRAW[v.void_reason] }}.</li>{% endfor %}</ul></section>{% endif %}
<section class="card"><h2>Audit log (public entries)</h2><div class="tw"><table><thead><tr><th>When (UTC)</th><th>Who</th><th>What</th></tr></thead><tbody>
{% for a in audit %}<tr><td>{{ a.ts[:16].replace('T', ' ') }}</td><td>{{ a.actor }}</td><td>{{ a.detail }}</td></tr>{% else %}<tr><td colspan="3" class="muted">No entries yet.</td></tr>{% endfor %}</tbody></table></div></section>{% endif %}{% endblock %}"""

T['admin.html'] = """{% extends 'base.html' %}{% block title %}Admin{% endblock %}{% block body %}<h1>Admin</h1>
<section class="card"><h2>1. Cycle</h2><p class="status s-{{ st }}">{{ LABEL[st] }}</p>{% if c %}<p>{{ c.name }}: deadline {{ c.deadline|fmt }}, drawing {{ c.drawing|fmt }}.</p>{% endif %}
{% if can_create or st == 'open' %}<form class="form" method="post" action="/admin/cycle">{{ csrf() }}
<label>Registration deadline (UTC)<input type="datetime-local" name="deadline" required value="{{ c.deadline[:16] if c and st == 'open' else '' }}"></label>
<label>Drawing date (UTC)<input type="datetime-local" name="drawing" required value="{{ c.drawing[:16] if c and st == 'open' else '' }}"></label>
<p class="muted">The deadline must be at least 6 months before the drawing.</p><button class="btn">{{ 'Update dates' if st == 'open' else 'Create new cycle' }}</button></form>
{% else %}<p class="muted">Dates are locked.</p>{% endif %}
{% if st == 'open' %}<form method="post" action="/admin/close" onsubmit="return confirm('Close registration now? The list and weights are locked permanently.')">{{ csrf() }}<button class="btn danger">Close registration now</button></form>{% endif %}</section>

<section class="card"><h2>2. Occupation weights</h2>
{% if weights %}<div class="tw"><table><thead><tr><th>Occupation</th><th class="num">Weight</th></tr></thead><tbody>{% for w in weights %}<tr><td>{{ w.occupation }}</td><td class="num">{{ '%g'|format(w.weight) }}</td></tr>{% endfor %}</tbody></table></div>
{% else %}<p class="warn">No weights configured: the draw is blocked.</p>{% endif %}
{% if st == 'open' %}<form class="form inline" method="post" action="/admin/weights">{{ csrf() }}<input name="occupation" placeholder="Occupation" required maxlength="80"><input name="weight" type="number" step="any" min="0.0001" placeholder="Weight" required><button class="btn">Set weight</button></form>
{% elif c %}<p class="muted">Locked.</p>{% endif %}</section>

<section class="card"><h2>3. Registrants</h2><div class="tw"><table><thead><tr><th>#</th><th>Name</th><th>Occupation</th><th>Status</th><th></th></tr></thead><tbody>
{% for r in regs %}<tr class="{{ '' if r.status == 'active' else 'dim' }}"><td>{{ r.id }}</td><td>{{ r.name }}</td><td>{{ r.occupation }}</td><td>{{ r.status }}{% if r.reason %}<br><small class="muted">{{ r.reason }}</small>{% endif %}</td>
<td>{% if r.status == 'active' %}<details><summary>Remove</summary><form class="form" method="post" action="/admin/remove">{{ csrf() }}<input type="hidden" name="rid" value="{{ r.id }}">
<select name="category">{% for k, v in REMOVE.items() %}<option value="{{ k }}">{{ v }}</option>{% endfor %}</select><textarea name="reason" required minlength="10" maxlength="1000" placeholder="Written reason (kept in the log)"></textarea>
<button class="btn danger">Remove</button></form></details>{% endif %}</td></tr>{% else %}<tr><td colspan="5" class="muted">None.</td></tr>{% endfor %}</tbody></table></div>
<p class="muted">After closure only removals for death, loss of citizenship or proven fraud are possible. Records are never deleted.</p></section>

<section class="card"><h2>4. Witnesses for draw #{{ att }}</h2>
<ul>{% for w in wit %}<li>{{ w.name }} &middot; {{ w.title }}</li>{% else %}<li class="muted">None recorded.</li>{% endfor %}</ul>
{% if c and st != 'open' and not live %}<form class="form inline" method="post" action="/admin/witness">{{ csrf() }}<input name="name" placeholder="Witness name" required maxlength="100"><input name="title" placeholder="Capacity / office" required maxlength="100"><button class="btn">Record witness</button></form>
{% else %}<p class="muted">Witnesses are recorded after registration closes and before the draw.</p>{% endif %}</section>

<section class="card"><h2>5. Draw</h2>
{% if live %}<p>Current draw #{{ live.attempt }} ({{ live.drawn_at|fmt }}): <b>{{ live.status }}</b>. <a href="/results">Results</a></p>
<h3>Redraw</h3><p class="muted">Only for death, proven fraud, software malfunction, identity fraud or loss of eligibility. This voids the current draw; the record stays.</p>
<form class="form" method="post" action="/admin/redraw" onsubmit="return confirm('Void the current draw?')">{{ csrf() }}<select name="category">{% for k, v in REDRAW.items() %}<option value="{{ k }}">{{ v }}</option>{% endfor %}</select>
<textarea name="reason" required minlength="10" maxlength="1000" placeholder="Written reason (kept in the log)"></textarea><button class="btn danger">Void draw and allow redraw</button></form>
{% elif c %}{% if blk %}<ul class="checks">{% for b in blk %}<li class="bad">{{ b }}</li>{% endfor %}</ul>{% else %}<p class="ok">All conditions are met.</p><a class="btn" href="/wheel">Open the wheel and run the draw</a>{% endif %}{% endif %}</section>

<section class="card"><h2>6. Audit log</h2><div class="tw"><table class="small"><thead><tr><th>When</th><th>Who</th><th>What</th></tr></thead><tbody>
{% for a in audit %}<tr><td>{{ a.ts[:19].replace('T', ' ') }}</td><td>{{ a.actor }} <small class="muted">({{ a.role }})</small></td><td>{{ a.detail }}{% if a.reason %}<br><small class="muted">Reason: {{ a.reason }}</small>{% endif %}</td></tr>{% endfor %}</tbody></table></div></section>{% endblock %}"""

T['president.html'] = """{% extends 'base.html' %}{% block title %}President{% endblock %}{% block body %}<h1>Presidential review</h1>
{% if not d %}<div class="card"><p>No draw has been held in the current cycle.</p></div>
{% else %}<section class="card"><h2>Draw #{{ d.attempt }}: {{ d.status }}</h2><p class="winner">{{ winner.name }}</p><p>{{ winner.occupation }} &middot; drawn {{ d.drawn_at|fmt }}</p>
<p>Witnesses: {% for w in wit %}{{ w.name }} ({{ w.title }}){{ ', ' if not loop.last }}{% endfor %}</p>
{% if d.status == 'pending' %}
<form class="form" method="post" action="/president/review">{{ csrf() }}<input type="hidden" name="decision" value="approve"><textarea name="reason" maxlength="1000" placeholder="Optional note"></textarea><button class="btn">Approve</button></form>
<h3>Deny</h3><p class="muted">Permitted only for fraud, identity error or ineligibility, with a written reason. No other denials.</p>
<form class="form" method="post" action="/president/review" onsubmit="return confirm('Deny this outcome?')">{{ csrf() }}<input type="hidden" name="decision" value="deny">
<select name="category">{% for k, v in DENY.items() %}<option value="{{ k }}">{{ v }}</option>{% endfor %}</select><textarea name="reason" required minlength="10" maxlength="1000" placeholder="Written reason (kept in the log)"></textarea><button class="btn danger">Deny</button></form>
{% endif %}</section>{% endif %}
{% if reviews %}<section class="card"><h2>Review history</h2><ul>{% for r in reviews %}<li>Draw #{{ r.attempt }}: {{ r.decision }}{% if r.category %} ({{ DENY[r.category] }}){% endif %} by {{ r.by_user }}, {{ r.at|fmt }}{% if r.reason %}<br><small class="muted">{{ r.reason }}</small>{% endif %}</li>{% endfor %}</ul></section>{% endif %}
<section class="card"><h2>Recent log</h2><div class="tw"><table class="small"><tbody>{% for a in audit %}<tr><td>{{ a.ts[:16].replace('T', ' ') }}</td><td>{{ a.actor }}</td><td>{{ a.detail }}</td></tr>{% endfor %}</tbody></table></div></section>{% endblock %}"""

# ---------------------------------------------------------------- stylesheet
CSS = r''':root{--red:#c8102e;--green:#007a3d;--blue:#0a3a8c;--ink:#1b2433;--muted:#5b6678;--bg:#f4f5f8;--line:#d9dde5}
*{box-sizing:border-box}
body{margin:0;font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg);display:flex;flex-direction:column;min-height:100vh}
h1,h2,h3{font-family:Georgia,"Times New Roman",serif;color:var(--blue);line-height:1.2}
h1{font-size:1.8rem;margin:.4em 0}h2{font-size:1.25rem;margin:0 0 .6em}h3{font-size:1.05rem;margin:1em 0 .3em}
a{color:var(--blue)}
.tri{display:flex;height:6px}.tri i{flex:1}.tri i:nth-child(1){background:var(--red)}.tri i:nth-child(2){background:var(--green)}.tri i:nth-child(3){background:var(--blue)}
header.top{background:#fff;border-bottom:1px solid var(--line);display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 20px;padding:10px 16px}
.brand{display:flex;align-items:center;gap:12px;text-decoration:none;color:var(--ink)}
.brand .flag{width:54px;height:auto;border:1px solid var(--line);flex:none}
.brand b{display:block;font:700 1.1rem Georgia,serif;color:var(--blue)}.brand small{color:var(--muted);font-size:.8rem}
nav{display:flex;flex-wrap:wrap;align-items:center;gap:2px 14px}nav a{text-decoration:none;padding:6px 2px;color:var(--ink);font-size:.95rem}nav a:hover{color:var(--red)}
nav form{margin:0}.who{color:var(--muted);font-size:.85rem}
button.link{background:none;border:0;color:var(--blue);cursor:pointer;font:inherit;padding:6px 2px;text-decoration:underline}
main{width:100%;max-width:980px;margin:0 auto;padding:12px 16px 32px;flex:1}
footer{border-top:1px solid var(--line);background:#fff;color:var(--muted);font-size:.8rem;text-align:center;padding:12px 16px}
.card{background:#fff;border:1px solid var(--line);border-top:3px solid var(--blue);border-radius:4px;padding:16px 18px;margin:14px 0}
.hero{display:flex;gap:24px;align-items:center;padding:18px 0}.hero .flag{width:200px;flex:none;border:1px solid var(--line);box-shadow:0 2px 6px rgba(0,0,0,.12)}
.hero h1{font-size:2rem;margin-top:0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.fact{border:1px solid var(--line);border-radius:4px;padding:12px 14px;background:var(--bg)}.fact span{display:block;color:var(--muted);font-size:.85rem}
.fact b{display:block;font-size:1.1rem;margin:2px 0}.cd{font:700 1.35rem ui-monospace,Consolas,monospace!important;color:var(--red)}
.status{display:inline-block;margin:0 0 .6em;padding:4px 12px;border-radius:99px;font-weight:600;font-size:.9rem;color:#fff;background:var(--muted)}
.s-open{background:var(--green)}.s-closed{background:var(--blue)}.s-drawn{background:#a05a00}.s-complete{background:var(--green)}.s-denied{background:var(--red)}
.muted{color:var(--muted)}.warn,.bad{color:var(--red)}.ok{color:var(--green)}.checks{padding-left:1.2em}
.btn{display:inline-block;background:var(--blue);color:#fff;border:1px solid var(--blue);border-radius:4px;padding:9px 18px;font:600 .95rem system-ui,sans-serif;text-decoration:none;cursor:pointer}
.btn:hover{filter:brightness(1.12)}.btn.alt{background:#fff;color:var(--blue)}.btn.danger{background:var(--red);border-color:var(--red)}.btn:disabled{opacity:.5;cursor:default}
.form label{display:block;margin:0 0 12px;font-weight:600;font-size:.92rem}
.form input:not([type=checkbox]),.form select,.form textarea{display:block;width:100%;max-width:520px;margin-top:4px;padding:9px 10px;border:1px solid #aab2c0;border-radius:4px;font:inherit;background:#fff}
.form textarea{min-height:70px;margin:6px 0 10px}.form select{margin:6px 0}
.form.narrow{max-width:420px;margin:24px auto}
.form.inline{display:flex;flex-wrap:wrap;gap:8px}.form.inline input{width:auto;flex:1 1 160px;margin:0}
.check{display:flex!important;gap:10px;font-weight:400!important}.check input{margin-top:5px;flex:none}
.flash{max-width:980px;margin:10px auto 0;padding:10px 16px;border-radius:4px;border:1px solid;width:calc(100% - 32px)}
.flash.ok{background:#e6f4ec;border-color:#9ad0b1;color:#0a5a2f}.flash.err{background:#fdeaec;border-color:#e6a3ac;color:#8c0b20}
.tw{overflow-x:auto}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:.8rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}.num{text-align:right}tr.dim td{color:var(--muted)}table.small{font-size:.85rem}
details summary{cursor:pointer;color:var(--blue)}
.winner{font:700 2rem Georgia,serif;margin:.1em 0;color:var(--ink)}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px}.kv dt{color:var(--muted)}.kv dd{margin:0}
/* wheel page: full screen */
body.fs{height:100vh;height:100svh;overflow:hidden}body.fs footer{display:none}
body.fs main{max-width:none;padding:0;position:relative;display:flex;align-items:center;justify-content:center;background:#0f1a2e}
#wrap{position:relative;margin-bottom:56px}#wheel{display:block;border-radius:50%;box-shadow:0 0 0 6px #fff,0 8px 30px rgba(0,0,0,.5)}
#pointer{position:absolute;top:-16px;left:50%;transform:translateX(-50%);border:14px solid transparent;border-top:30px solid #fff;border-bottom:0;filter:drop-shadow(0 2px 2px rgba(0,0,0,.5))}
#panel{position:absolute;left:10px;right:10px;bottom:10px;margin:auto;max-width:640px;background:rgba(255,255,255,.96);border-radius:6px;padding:10px 14px;text-align:center;font-size:.92rem}
#panel .btn{margin-top:8px}
@media(max-width:640px){.hero{flex-direction:column;align-items:flex-start}.hero .flag{width:140px}.hero h1{font-size:1.6rem}.grid2{grid-template-columns:1fr}
 .brand b{font-size:1rem}th,td{padding:6px}.kv{grid-template-columns:1fr}.kv dd{margin-bottom:6px}}
'''

app = Flask(__name__)
app.jinja_loader = DictLoader(T)


def _secret():
    p = os.path.join(os.path.dirname(DB), 'secret.key')
    if not os.path.exists(p):
        with open(p, 'w') as f: f.write(secrets.token_hex(32))
        os.chmod(p, 0o600)
    return open(p).read().strip()
app.secret_key = _secret()
app.config.update(SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=bool(os.environ.get('AVENA_HTTPS')), PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
app.template_filter('fmt')(lambda s: (s[:16].replace('T', ' ') + ' UTC') if s else '')

# ---------------------------------------------------------------- database
SCHEMA = """
create table if not exists users(id integer primary key, username text unique not null collate nocase, pw text not null,
  role text not null check(role in ('citizen','admin','president')), created text not null);
create table if not exists cycles(id integer primary key, name text not null, deadline text not null, drawing text not null,
  status text not null default 'open', closed_at text, closed_by text, created text not null);
create table if not exists weights(id integer primary key, cycle_id int not null, occupation text not null,
  weight real not null check(weight>0), unique(cycle_id, occupation collate nocase));
create table if not exists regs(id integer primary key, cycle_id int not null, user_id int not null, name text not null,
  occupation text not null, consent int not null, status text not null default 'active', created text not null,
  changed text, reason text, unique(cycle_id, user_id));
create table if not exists witnesses(id integer primary key, cycle_id int not null, attempt int not null, name text not null,
  title text not null, by_user text not null, created text not null, unique(cycle_id, attempt, name collate nocase));
create table if not exists draws(id integer primary key, cycle_id int not null, attempt int not null, winner_reg int not null,
  drawn_at text not null, drawn_by text not null, roll real not null, total real not null, snapshot text not null,
  witnesses text not null, status text not null default 'pending', void_reason text, void_text text, voided_by text,
  voided_at text, unique(cycle_id, attempt));
create table if not exists reviews(id integer primary key, draw_id int not null, decision text not null, category text,
  reason text, by_user text not null, at text not null);
create table if not exists audit(id integer primary key, ts text not null, actor text not null, role text not null,
  action text not null, detail text not null, reason text, public int not null default 0);
"""


def init_db():
    c = sqlite3.connect(DB, isolation_level=None)
    c.executescript(SCHEMA)
    for t in ('users', 'cycles', 'weights', 'regs', 'witnesses', 'draws', 'reviews', 'audit'):  # never delete
        c.execute(f"create trigger if not exists nodel_{t} before delete on {t} begin select raise(abort,'Records are never deleted.'); end")
    for t in ('audit', 'witnesses', 'reviews'):  # append-only
        c.execute(f"create trigger if not exists noupd_{t} before update on {t} begin select raise(abort,'Records are append-only.'); end")
    for role in ('admin', 'president'):
        if not c.execute('select 1 from users where role=?', (role,)).fetchone():
            pw = os.environ.get(f'AVENA_{role.upper()}_PW')
            shown = '(from environment)' if pw else (pw := secrets.token_urlsafe(12))
            c.execute('insert into users(username,pw,role,created) values(?,?,?,?)', (role, generate_password_hash(pw), role, iso(now())))
            print(f'  Created {role!r} account - password: {shown}')
    c.close()


def db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB, isolation_level=None); g.db.row_factory = sqlite3.Row
    return g.db
@app.teardown_appcontext
def _close(_):
    d = g.pop('db', None)
    if d: d.close()
def q(sql, *a): return db().execute(sql, a).fetchall()
def q1(sql, *a): return db().execute(sql, a).fetchone()
def ex(sql, *a): return db().execute(sql, a)
@contextmanager
def tx():
    db().execute('begin immediate')
    try: yield
    except BaseException: db().execute('rollback'); raise
    else: db().execute('commit')


def log(action, detail, reason=None, public=0, actor=None, role=None):
    u = g.get('user')
    ex('insert into audit(ts,actor,role,action,detail,reason,public) values(?,?,?,?,?,?,?)', iso(now()),
       actor or (u['username'] if u else 'anonymous'), role or (u['role'] if u else '-'), action, detail, reason, public)


# ---------------------------------------------------------------- cycle logic
def cycle(): return q1('select * from cycles order by id desc limit 1')
def live_draw(cid): return q1("select * from draws where cycle_id=? and status!='voided' order by attempt desc limit 1", cid)
def attempt(c): return q1('select count(*) n from draws where cycle_id=?', c['id'])['n'] + 1


def state(c):
    if not c: return 'none'
    d = live_draw(c['id'])
    return {'pending': 'drawn', 'approved': 'complete', 'denied': 'denied'}[d['status']] if d else c['status']


def sync():  # registration closes automatically at the deadline
    c = cycle()
    if c and c['status'] == 'open' and now() >= parse(c['deadline']):
        with tx():
            if ex("update cycles set status='closed', closed_at=?, closed_by='system' where id=? and status='open'", c['deadline'], c['id']).rowcount:
                log('registration_closed', 'Registration closed automatically at the deadline. List and weights are locked.', public=1, actor='system', role='system')


def pool(c):
    """Active registrants with a configured weight, minus winners of voided draws (unless voided for software malfunction)."""
    wm = {r['occupation'].lower(): r['weight'] for r in q('select * from weights where cycle_id=?', c['id'])}
    excl = {d['winner_reg'] for d in q("select winner_reg from draws where cycle_id=? and status='voided' and void_reason!='software_malfunction'", c['id'])}
    rows, missing = [], set()
    for r in q("select * from regs where cycle_id=? and status='active' order by id", c['id']):
        w = wm.get(r['occupation'].strip().lower())
        if w is None: missing.add(r['occupation'])
        elif r['id'] not in excl: rows.append(dict(id=r['id'], name=r['name'], occupation=r['occupation'], weight=w))
    return rows, sorted(missing), excl


def blockers(c):
    if not c: return ['No cycle exists.']
    if live_draw(c['id']): return ['The wheel has already run for this cycle.']
    b = []
    if state(c) == 'open': b.append('Registration is still open - close it first.')
    if not q1('select 1 from weights where cycle_id=?', c['id']): b.append('No occupation weights are configured.')
    rows, missing, _ = pool(c)
    if missing: b.append('No weight set for: ' + ', '.join(missing) + '.')
    if not rows: b.append('There are no eligible registrants.')
    n = q1('select count(*) n from witnesses where cycle_id=? and attempt=?', c['id'], attempt(c))['n']
    if n < 3: b.append(f'At least 3 witnesses must be recorded first ({n} recorded).')
    return b


def pick(rows):  # weighted random selection, done here on the server only
    total = sum(r['weight'] for r in rows); roll = random.SystemRandom().uniform(0, total); acc = 0
    for r in rows:
        acc += r['weight']
        if roll < acc: return r, roll, total
    return rows[-1], roll, total


def wheel_payload(c):
    d = live_draw(c['id']) if c else None
    if d:
        snap = json.loads(d['snapshot']); tot = sum(s['weight'] for s in snap)
        return dict(drawn=True, slices=[dict(name=s['name'], occupation=s['occupation'], pct=s['weight'] / tot * 100) for s in snap],
                    winner=next(i for i, s in enumerate(snap) if s['id'] == d['winner_reg']), drawn_at=d['drawn_at'], status=d['status'])
    rows, _, _ = pool(c) if c else ([], 0, 0); tot = sum(r['weight'] for r in rows); b = blockers(c)
    return dict(drawn=False, winner=None, blockers=b, can_run=bool(g.user and g.user['role'] == 'admin' and not b),
                slices=[dict(name=r['name'], occupation=r['occupation'], pct=r['weight'] / tot * 100) for r in rows] if tot else [])


# ---------------------------------------------------------------- auth / request hooks
def need(*roles):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            if not g.user: return redirect(url_for('login', next=request.path))
            if g.user['role'] not in roles: abort(403)
            return f(*a, **k)
        return w
    return deco


@app.before_request
def pre():
    g.user = q1('select * from users where id=?', session['uid']) if session.get('uid') else None
    if request.method == 'POST':
        t = request.form.get('_csrf') or request.headers.get('X-CSRF', '')
        if not t or not secrets.compare_digest(t, session.get('csrf', '')): abort(400, 'Invalid or missing security token. Reload the page and try again.')
    sync()


@app.context_processor
def ctx():
    session.setdefault('csrf', secrets.token_hex(16))
    return dict(user=g.user, FLAG=FLAG, LABEL=LABEL, REMOVE=REMOVE, DENY=DENY, REDRAW=REDRAW, token=session['csrf'],
                csrf=lambda: Markup(f'<input type="hidden" name="_csrf" value="{session["csrf"]}">'))


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
def err(e): return render_template('msg.html', e=e), e.code


DUMMY = generate_password_hash('x')
def back(msg, ok=False, to='admin'): flash(msg, 'ok' if ok else 'err'); return redirect(url_for(to))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        u = clean(request.form.get('username'), 1, 32) or ''; p = request.form.get('password', '')
        if q1("select count(*) n from audit where action='login_failed' and actor=? and ts>?", u, iso(now() - timedelta(minutes=10)))['n'] >= 5:
            flash('Too many failed attempts. Try again in 10 minutes.', 'err'); return redirect(request.url)
        row = q1('select * from users where username=?', u)
        if row and check_password_hash(row['pw'], p):
            session.clear(); session['uid'] = row['id']; session.permanent = True
            log('login', 'Logged in', actor=row['username'], role=row['role'])
            nxt = request.args.get('next', '/')
            return redirect(nxt if re.fullmatch(r'/[A-Za-z0-9_\-/]*', nxt) else '/')
        if not row: check_password_hash(DUMMY, p)
        log('login_failed', 'Failed login', actor=u or '?', role='-')
        flash('Invalid username or password.', 'err'); return redirect(request.url)
    return render_template('login.html')


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        f = request.form; u = (f.get('username') or '').strip(); p = f.get('password', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{3,32}', u): flash('Username: 3-32 letters, digits, dot, dash or underscore.', 'err')
        elif len(p) < 10: flash('Password must be at least 10 characters.', 'err')
        elif p != f.get('confirm'): flash('Passwords do not match.', 'err')
        else:
            try: ex('insert into users(username,pw,role,created) values(?,?,?,?)', u, generate_password_hash(p), 'citizen', iso(now()))
            except sqlite3.IntegrityError: flash('That username is taken.', 'err')
            else:
                row = q1('select * from users where username=?', u); session.clear(); session['uid'] = row['id']; session.permanent = True
                log('signup', 'Citizen account created', actor=u, role='citizen'); return redirect('/register')
        return redirect(request.url)
    return render_template('signup.html')


@app.post('/logout')
def logout():
    if g.user: log('logout', 'Logged out')
    session.clear(); return redirect('/')


# ---------------------------------------------------------------- public pages
@app.get('/style.css')
def css(): return Response(CSS, mimetype='text/css')


@app.get('/')
def home():
    c = cycle()
    n = q1("select count(*) n from regs where cycle_id=? and status='active'", c['id'])['n'] if c else 0
    return render_template('home.html', c=c, st=state(c), n=n)


@app.get('/register')
def register():
    c = cycle(); mine = q1('select * from regs where cycle_id=? and user_id=?', c['id'], g.user['id']) if c and g.user else None
    occs = [r['occupation'] for r in q('select occupation from weights where cycle_id=? order by occupation', c['id'])] if c else []
    return render_template('register.html', c=c, st=state(c), mine=mine, occs=occs)


@app.post('/register')
@need('citizen')
def register_post():
    c = cycle(); f = request.form
    if not c or state(c) != 'open': return back('Registration is closed.', to='register')
    name, occ = clean(f.get('name'), 2, 100), clean(f.get('occupation'), 2, 80)
    if not name or not occ: return back('Enter your name and occupation.', to='register')
    if f.get('consent') != 'on': return back('You must tick the consent box to register.', to='register')
    try: ex('insert into regs(cycle_id,user_id,name,occupation,consent,created) values(?,?,?,?,1,?)', c['id'], g.user['id'], name, occ, iso(now()))
    except sqlite3.IntegrityError: return back('You already have a registration in this cycle (one per citizen per cycle).', to='register')
    log('registered', f'{name} registered as "{occ}" with consent.')
    return back('You are registered. Your name, occupation and share of the wheel are public.', True, 'register')


@app.post('/withdraw')
@need('citizen')
def withdraw():
    c = cycle()
    if not c or state(c) != 'open': return back('Withdrawal is only possible before the deadline.', to='register')
    r = q1("select * from regs where cycle_id=? and user_id=? and status='active'", c['id'], g.user['id'])
    if not r: return back('No active registration to withdraw.', to='register')
    ex("update regs set status='withdrawn', changed=?, reason='Withdrawn by citizen before the deadline' where id=?", iso(now()), r['id'])
    log('withdrawn', f"Registrant #{r['id']} withdrew before the deadline.")
    return back('Your registration has been withdrawn.', True, 'register')


@app.get('/list')
def plist():
    c = cycle(); rows, missing, excl = pool(c) if c else ([], [], set()); tot = sum(r['weight'] for r in rows)
    regs = q('select * from regs where cycle_id=? order by id', c['id']) if c else []
    return render_template('list.html', c=c, st=state(c), regs=regs, pct={r['id']: r['weight'] / tot * 100 for r in rows} if tot else {}, excl=excl)


@app.get('/wheel')
def wheel(): return render_template('wheel.html')


@app.get('/api/wheel')
def api_wheel(): return jsonify(wheel_payload(cycle()))


@app.post('/api/draw')
@need('admin')
def api_draw():
    c = cycle()
    with tx():
        b = blockers(c)
        if b: return jsonify(error=' '.join(b)), 409
        rows, _, _ = pool(c); win, roll, total = pick(rows); att = attempt(c)
        snap = [dict(id=r['id'], name=r['name'], occupation=r['occupation'], weight=r['weight']) for r in rows]
        wit = [dict(name=w['name'], title=w['title']) for w in q('select name,title from witnesses where cycle_id=? and attempt=? order by id', c['id'], att)]
        ex('insert into draws(cycle_id,attempt,winner_reg,drawn_at,drawn_by,roll,total,snapshot,witnesses) values(?,?,?,?,?,?,?,?,?)',
           c['id'], att, win['id'], iso(now()), g.user['username'], roll, total, json.dumps(snap), json.dumps(wit))
        log('draw', f"Draw #{att} run: weighted random selection over {len(rows)} registrants (total weight {total:g}, roll {roll:.6f}). "
                    f"Winner: registrant #{win['id']}. {len(wit)} witnesses recorded.", public=1)
    return jsonify(wheel_payload(c))


@app.get('/results')
def results():
    c = cycle(); d = live_draw(c['id']) if c else None
    draws = q('select * from draws where cycle_id=? order by attempt', c['id']) if c else []
    winner = q1('select * from regs where id=?', d['winner_reg']) if d else None
    rev = q1('select * from reviews where draw_id=? order by id desc limit 1', d['id']) if d else None
    return render_template('results.html', c=c, st=state(c), d=d, winner=winner, rev=rev, draws=draws,
                           wit=json.loads(d['witnesses']) if d else [], voided=[x for x in draws if x['status'] == 'voided'],
                           audit=q('select * from audit where public=1 order by id desc limit 40'))


# ---------------------------------------------------------------- admin
@app.get('/admin')
@need('admin')
def admin():
    c = cycle(); st = state(c); live = live_draw(c['id']) if c else None
    return render_template('admin.html', c=c, st=st, live=live, can_create=(not c or st == 'complete'),
        weights=q('select * from weights where cycle_id=? order by occupation collate nocase', c['id']) if c else [],
        regs=q('select * from regs where cycle_id=? order by id', c['id']) if c else [],
        wit=q('select * from witnesses where cycle_id=? and attempt=? order by id', c['id'], attempt(c)) if c else [], att=attempt(c) if c else 1,
        blk=blockers(c) if c and not live else [], audit=q('select * from audit order by id desc limit 200'))


@app.post('/admin/cycle')
@need('admin')
def a_cycle():
    f = request.form; c = cycle(); st = state(c); dl, dr = pdate(f.get('deadline')), pdate(f.get('drawing'))
    if not dl or not dr: return back('Enter both dates.')
    if dl <= now(): return back('The registration deadline must be in the future.')
    if dl > minus_months(dr, 6): return back('Registration must close at least 6 months before the drawing.')
    if c and st == 'open':
        ex('update cycles set deadline=?, drawing=? where id=?', iso(dl), iso(dr), c['id'])
        log('cycle_updated', f"{c['name']} dates changed: deadline {c['deadline']} -> {iso(dl)}, drawing {c['drawing']} -> {iso(dr)}.", public=1)
    elif not c or st == 'complete':
        n = q1('select count(*) n from cycles')['n'] + 1
        ex('insert into cycles(name,deadline,drawing,created) values(?,?,?,?)', f'Cycle {n}', iso(dl), iso(dr), iso(now()))
        log('cycle_created', f'Cycle {n} created: deadline {iso(dl)}, drawing {iso(dr)}.', public=1)
    else: return back('Cycle dates are locked once registration has closed.')
    return back('Cycle saved.', True)


@app.post('/admin/close')
@need('admin')
def a_close():
    c = cycle()
    if not c: return back('No cycle.')
    with tx():
        if ex("update cycles set status='closed', closed_at=?, closed_by=? where id=? and status='open'", iso(now()), g.user['username'], c['id']).rowcount:
            log('registration_closed', 'Registration closed by Admin. List and weights are now locked.', public=1)
    return back('Registration is closed.', True)


@app.post('/admin/weights')
@need('admin')
def a_weights():
    c = cycle(); f = request.form
    if not c or state(c) != 'open': return back('Weights are locked once registration closes.')
    occ = clean(f.get('occupation'), 2, 80)
    try: w = float(f.get('weight', ''))
    except ValueError: w = None
    if not occ or w is None or not math.isfinite(w) or w <= 0: return back('Enter an occupation and a weight greater than 0.')
    old = q1('select * from weights where cycle_id=? and occupation=? collate nocase', c['id'], occ)
    if old:
        ex('update weights set weight=? where id=?', w, old['id']); log('weight_changed', f"Weight for \"{old['occupation']}\": {old['weight']:g} -> {w:g}.", public=1)
    else:
        ex('insert into weights(cycle_id,occupation,weight) values(?,?,?)', c['id'], occ, w); log('weight_set', f'Weight for "{occ}" set to {w:g}.', public=1)
    return back('Weight saved.', True)


@app.post('/admin/witness')
@need('admin')
def a_witness():
    c = cycle(); f = request.form
    if not c or state(c) == 'open': return back('Witnesses are recorded after registration closes.')
    if live_draw(c['id']): return back('A draw is already in force. Void it with a redraw reason before recording new witnesses.')
    name, title = clean(f.get('name'), 2, 100), clean(f.get('title'), 2, 100)
    if not name or not title: return back('Enter the witness name and capacity.')
    try: ex('insert into witnesses(cycle_id,attempt,name,title,by_user,created) values(?,?,?,?,?,?)', c['id'], attempt(c), name, title, g.user['username'], iso(now()))
    except sqlite3.IntegrityError: return back('That witness is already recorded for this draw.')
    log('witness_added', f'Witness recorded for draw #{attempt(c)}: {name} ({title}).', public=1)
    return back('Witness recorded.', True)


@app.post('/admin/remove')
@need('admin')
def a_remove():
    c = cycle(); f = request.form; cat = f.get('category'); text = clean(f.get('reason'), 10, 1000)
    if cat not in REMOVE or not text: return back('Choose a permitted reason and give a written reason (10+ characters).')
    r = q1("select * from regs where id=? and cycle_id=? and status='active'", f.get('rid'), c['id']) if c else None
    if not r: return back('Registrant not found or not active.')
    with tx():
        ex("update regs set status='removed', changed=?, reason=? where id=?", iso(now()), f'{REMOVE[cat]}: {text}', r['id'])
        log('removed', f"Registrant #{r['id']} ({r['name']}) removed - {REMOVE[cat]}.", reason=text, public=1)
    return back('Registrant removed (record kept).', True)


@app.post('/admin/redraw')
@need('admin')
def a_redraw():
    c = cycle(); f = request.form; cat = f.get('category'); text = clean(f.get('reason'), 10, 1000); d = live_draw(c['id']) if c else None
    if not d: return back('There is no draw to redo.')
    if cat not in REDRAW or not text: return back('Choose a permitted redraw reason and give a written reason (10+ characters).')
    with tx():
        ex("update draws set status='voided', void_reason=?, void_text=?, voided_by=?, voided_at=? where id=?", cat, text, g.user['username'], iso(now()), d['id'])
        log('redraw', f"Draw #{d['attempt']} voided for redraw - {REDRAW[cat]}.", reason=text, public=1)
    return back('Draw voided. Record at least 3 witnesses, then run the wheel again.', True)


# ---------------------------------------------------------------- president
@app.get('/president')
@need('president')
def president():
    c = cycle(); d = live_draw(c['id']) if c else None
    return render_template('president.html', c=c, st=state(c), d=d, winner=q1('select * from regs where id=?', d['winner_reg']) if d else None,
        wit=json.loads(d['witnesses']) if d else [], audit=q('select * from audit order by id desc limit 60'),
        reviews=q('select r.*, d.attempt from reviews r join draws d on d.id=r.draw_id order by r.id desc'))


@app.post('/president/review')
@need('president')
def p_review():
    c = cycle(); d = live_draw(c['id']) if c else None; f = request.form
    if not d or d['status'] != 'pending': return back('There is no draw awaiting review.', to='president')
    dec = f.get('decision'); cat = f.get('category'); text = clean(f.get('reason'), 10, 1000) if f.get('reason', '').strip() else None
    if dec == 'approve':
        with tx():
            ex("update draws set status='approved' where id=?", d['id'])
            ex('insert into reviews(draw_id,decision,reason,by_user,at) values(?,?,?,?,?)', d['id'], 'approved', text, g.user['username'], iso(now()))
            log('review_approved', f"President approved the outcome of draw #{d['attempt']}.", reason=text, public=1)
        return back('Approved.', True, 'president')
    if dec == 'deny':
        if cat not in DENY or not text: return back('Denial requires a permitted ground (fraud, identity error or ineligibility) and a written reason (10+ characters).', to='president')
        with tx():
            ex("update draws set status='denied' where id=?", d['id'])
            ex('insert into reviews(draw_id,decision,category,reason,by_user,at) values(?,?,?,?,?,?)', d['id'], 'denied', cat, text, g.user['username'], iso(now()))
            log('review_denied', f"President denied draw #{d['attempt']} - ground: {DENY[cat]}.", reason=text, public=1)
        return back('Denied. The Admin may now authorise a redraw.', True, 'president')
    return back('Choose approve or deny.', to='president')


init_db()
if __name__ == '__main__':
    app.run(host=os.environ.get('HOST', '127.0.0.1'), port=int(os.environ.get('PORT', 5000)))
