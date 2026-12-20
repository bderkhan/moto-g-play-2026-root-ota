#!/usr/bin/env python3
"""Render Home nodes from the two mower-host state files, without touching either device."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

OUT = Path.home() / 'Documents/Assistant/data/pages/hacker/node-fleet.html'
SSH = Path.home() / '.local/bin/mowerpc-ssh'
NODES = {'Moto': ('moto-update-watch', 'Moto G Play 2026', 'Bedroom kiosk phone'),
         'Fire': ('fire-node', 'Fire HD 10', 'Wall panel')}
CSS = '''
:root{color-scheme:dark;--ink:#eff5fa;--dim:#a0b3c4;--line:#2a3948;--panel:#111c27}
*{box-sizing:border-box}body{margin:0;background:#09111b;color:var(--ink);font:15px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1120px;margin:auto;padding:clamp(16px,4vw,48px)}header,.row,section,footer{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}
header{margin-bottom:26px}h1,h2,p{margin:0}h1{font-size:clamp(30px,4vw,42px);letter-spacing:-.045em}h2{font-size:21px;letter-spacing:-.025em}
small,footer,th,.dim{color:var(--dim);font-size:13px}section{align-items:stretch;gap:18px}article,.events{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow-wrap:anywhere}
article{flex:1 1 365px;min-width:0;padding:22px;display:flex;flex-direction:column}.row{align-items:flex-start}.chip,.pill{border-radius:24px;color:var(--dim);background:#202f3e}
.chip{padding:6px 15px;font-size:17px;font-weight:700}.pill{padding:5px 10px;font-size:13px;font-weight:550}.ok{background:#103c35;color:#82ecc1}.warn{background:#433421;color:#ffcf85}.bad{background:#482833;color:#ffabb5}
.build{margin:22px 0 15px}.build strong{display:block;font-size:18px}.pills{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:20px}.charge{border-top:1px solid var(--line);padding-top:14px;margin-top:auto}.poll{margin-top:10px}
.events{margin:26px 0 16px;overflow:hidden}.events h2{padding:18px 22px}table{border-collapse:collapse;width:100%;text-align:left;font-size:14px}td,th{padding:12px 18px;border-top:1px solid var(--line);vertical-align:top}th{font-weight:500;background:#15212d}td:first-child{white-space:nowrap;color:var(--dim)}code{color:#b7cff3}
@media(max-width:720px){article{padding:16px}thead{display:none}tr{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;border-top:1px solid var(--line);padding:12px 16px}td{border:0;padding:0}td:nth-child(n+3){grid-column:1/-1}td:nth-child(2){text-align:right}}
'''


def fetch(node):
    directory = NODES[node][0]
    try:
        data = subprocess.check_output([str(SSH), f'cat ~/.local/state/{directory}/state.json'],
                                       stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=18)
        state = json.loads(data)
        if not isinstance(state, dict):
            raise ValueError('expected object')
        return state
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f'{node}: no data ({type(exc).__name__})', file=sys.stderr)
        return {}


def obj(value):
    return value if isinstance(value, dict) else {}


def text(value):
    return escape(str(value)) if value is not None and value != '' else '—'


def timestamp(value):
    try:
        d = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone()
    except (ValueError, OSError, OverflowError):
        return None


def stamp(d):
    return d.strftime('%b %d · %H:%M %Z') if d else '—'


def pill(label, value=None):
    tone = 'ok' if value is True else 'warn' if value is False else ''
    return f'<span class="pill {tone}">{escape(label)}</span>'


def flag(label, value, missing='unknown'):
    note = 'OK' if value is True else 'down' if value is False else missing
    return pill(f'{label}: {note}', value)


def charge_line(p):
    c = obj(p.get('charge'))
    if not c:
        return 'no data'
    parts = [text(c.get('battery_percent')) + '%', text(c.get('state'))]
    if c.get('pause_reason'):
        parts[-1] += ' (' + text(c['pause_reason']) + ')'
    if c.get('temperature_deci_c') is not None and isinstance(c['temperature_deci_c'], (int, float)):
        parts.append(f"{c['temperature_deci_c']/10:g} °C")
    if c.get('pause_at') is not None:
        parts.append(f"pause {text(c['pause_at'])}% / resume {text(c.get('resume_at'))}%")
    if c.get('monthly_enabled') is not None:
        parts.append('monthly on' if c['monthly_enabled'] else 'monthly off')
    if p.get('charge_daemon_ok') is False:
        parts.append('last reported · daemon down')
    return ' · '.join(parts)


def card(node, state, now):
    _, title, role = NODES[node]
    p = obj(state.get('last_poll'))
    b = obj(state.get('last_good_build'))
    moto = node == 'Moto'
    at = timestamp(p.get('at'))
    outcome = p.get('outcome')
    offline = outcome in ('offline', 'unreachable', 'identity_mismatch')
    stale = at and (now - at).total_seconds() > 2100
    root = p.get('root' if moto else 'root_ok')
    adb = False if offline else (True if moto and outcome == 'ok' else p.get('adb_tcp_ok'))
    access = p.get('access_watchdog_ok')
    missing = 'not installed' if p.get('access_note') == 'not_installed' else 'unknown'
    pills = [flag('Root', root), flag('ADB' if moto else 'ADB TCP', adb), flag('Watchdog', access, missing)]
    degraded = outcome != 'ok' or not at or stale or root is not True or adb is not True or access is False
    if moto:
        pills.append(pill('auto-OTA + keeper'))
        if p.get('staged'):
            pills.append(pill('OTA staged'))
    else:
        blocked = p.get('ota_blocked')
        mode = 'OTA blocked' if blocked is True else 'keeper: root-after-OTA' if blocked is False else 'OTA unknown'
        pills.append(pill(mode, blocked))
        pills.append(flag('Charger', p.get('charge_daemon_ok')))
        if p.get('kiosk_foreground') is False:
            pills.append(pill('Kiosk in background', False))
        degraded = degraded or blocked is False or p.get('charge_daemon_ok') is False or p.get('kiosk_foreground') is False
    if not outcome:
        status, tone = 'no data', ''
    elif offline:
        status, tone = 'offline', 'bad'
    elif degraded:
        status, tone = 'degraded', 'warn'
    else:
        status, tone = 'OK', 'ok'
    details = ['Incremental ' + text(b.get('incremental'))]
    if moto:
        details.insert(0, 'Slot ' + text(b.get('slot')))
        patch = b.get('patch_level') or b.get('security_patch')
        if patch:
            details.append('Patch ' + text(patch))
    elif p.get('uptime_seconds') is not None:
        details.append('Uptime ' + text(p['uptime_seconds']) + ' s')
    poll = stamp(at) + (' · stale' if stale else '')
    if outcome and outcome != 'ok':
        poll += ' · ' + text(outcome)
    return f'''<article><div class="row"><div><h2>{title}</h2><small>{role}</small></div>
<span class="chip {tone}">{status}</span></div>
<div class="build"><small>Last known build</small><strong>{text(b.get('build_id') or b.get('id'))}</strong>
<span class="dim">{' · '.join(details)}</span></div><div class="pills">{''.join(pills)}</div>
<p class="charge">Charge · {charge_line(p)}</p><p class="poll dim">Last poll · {poll}</p></article>'''


def events(states):
    rows = []
    for node, state in states.items():
        history = state.get('history')
        if not isinstance(history, list):
            continue
        for entry in history:
            e = obj(entry)
            at = timestamp(e.get('at'))
            if not at:
                continue
            row = (f'<tr><td>{stamp(at)}</td><td>{node}</td><td><code>{text(e.get("kind"))}</code></td>'
                   f'<td>{text(e.get("message"))}</td></tr>')
            rows.append((at, row))
    rows.sort(key=lambda item: item[0], reverse=True)
    return ''.join(row for _, row in rows[:20]) or '<tr><td colspan="4">No recent events</td></tr>'


def render(states):
    now = datetime.now().astimezone()
    cards = ''.join(card(node, states[node], now) for node in NODES)
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60"><title>Home nodes</title><style>{CSS}</style></head>
<body><main><header><h1>Home nodes</h1><small>Generated {stamp(now)}</small></header><section>{cards}</section>
<div class="events"><h2>Recent events</h2><table><thead><tr><th>Time</th><th>Node</th><th>Kind</th><th>Message</th></tr></thead>
<tbody>{events(states)}</tbody></table></div><footer><span>Polls · Moto 15 min · Fire 15 min</span>
<span>Page reloads every 60 s · Stale after 35 min</span></footer></main></body></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help=f'HTML destination (default: {OUT})')
    parser.add_argument('--print', action='store_true', dest='preview', help='print only unless --out is explicit')
    args = parser.parse_args()
    with ThreadPoolExecutor(2) as pool:
        page = render(dict(zip(NODES, pool.map(fetch, NODES))))
    if args.preview:
        print(page)
    if not args.preview or args.out:
        path = (args.out or OUT).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as f:
            f.write(page + '\n')
        os.replace(f.name, path)


if __name__ == '__main__':
    main()
