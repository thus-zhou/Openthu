"""Session keepalive: one pass that touches info and Learn.

Course selection (zhjwxk) is listed as ``NOT_KEPT``: its entry always goes to
its own password form, so it cannot be touched without signing in.

The touch itself only reuses stored cookies: the gateway ``keepalive`` command
reads with ``authenticate=false`` and the Learn check is the provider's own
homepage read.  A site whose session is gone is reported as ``LOGIN_REQUIRED``.

With ``relogin=True`` (the user asked for this on 2026-12-11) a signed-out info
or Learn runs Openthu's ordinary ``login`` once, with the credentials already
stored on this machine.  It is capped so a background job can never hammer the
unified-auth service:

* at most one login per pass and ``RELOGIN_DAILY_LIMIT`` per rolling 24 hours;
* ``TWO_FACTOR_REQUIRED``, ``BAD_CREDENTIALS`` or missing credentials stop all
  automatic logins until a later pass finds the sites signed in again (that
  is, until the user has signed in by hand);
* each stop, an exhausted budget, or a login that did not bring the sites
  back is notified once.

The last result goes to ``keepalive-status.json`` in the state directory (site
ids, states, times and login attempt times only).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import source_state
from .paths import default_paths

STATUS_FILE = 'keepalive-status.json'
SIGNED_IN = {'ALIVE', 'TOUCHED_UNVERIFIED'}
NAMES = {'info': 'info 门户', 'xk': '选课系统', 'learn': '网络学堂'}
RELOGIN_SITES = ('info', 'learn')
RELOGIN_DAILY_LIMIT = 6
# Codes after which retrying in the background cannot help and may lock the
# account; only a manual sign-in clears them.
RELOGIN_STOP_CODES = {'TWO_FACTOR_REQUIRED', 'BAD_CREDENTIALS', 'ACCOUNT_CREDENTIALS_UNAVAILABLE'}


def state_dir(env=None) -> Path:
    env = os.environ if env is None else env
    override = env.get('OPENTHU_STATE_DIR') or env.get('THU_ASSISTANT_STATE_DIR')
    return Path(override) if override else default_paths(env=env).state_dir


def _learn_state(assistant) -> dict:
    try:
        result = assistant.call('get_login_status', {})
    except Exception as error:  # noqa: BLE001 - reported per site, never raised
        return {'id': 'learn', 'state': 'ERROR', 'error': _code(error)}
    status = result.get('status') or {}
    if status.get('authenticated') is True:
        return {'id': 'learn', 'state': 'ALIVE'}
    if status.get('error_code'):
        return {'id': 'learn', 'state': 'ERROR', 'error': str(status['error_code'])}
    return {'id': 'learn', 'state': 'LOGIN_REQUIRED'}


def _code(error) -> str:
    code = getattr(error, 'code', None)
    return code if isinstance(code, str) and code else type(error).__name__


def run_once(assistant) -> dict:
    """Touch every site once and return the per-site states."""
    try:
        raw = assistant.bridge('keepalive')
        targets = [dict(row) for row in raw.get('targets', []) if isinstance(row, dict)]
    except Exception as error:  # noqa: BLE001 - the Learn check still runs
        targets = [{'id': 'info', 'state': 'ERROR', 'error': _code(error)}]
    targets.append(_learn_state(assistant))
    # Course selection's entry always goes to its password form, so there is
    # nothing to touch without signing in; say so instead of guessing.
    targets.append({'id': 'xk', 'state': 'NOT_KEPT', 'reason': 'ENTRY_REQUIRES_PASSWORD_LOGIN'})
    return {'status': 'KEEPALIVE_CHECKED', 'checked_at': source_state.now_iso(), 'targets': targets}


def newly_signed_out(previous: dict | None, current: dict) -> list[str]:
    """Sites that were signed in last pass and now need a login."""
    before = {row.get('id'): row.get('state') for row in (previous or {}).get('targets', [])}
    return [row['id'] for row in current['targets']
            if row.get('state') == 'LOGIN_REQUIRED' and before.get(row['id']) in SIGNED_IN]


def load_status(directory: Path) -> dict | None:
    try:
        return json.loads((directory / STATUS_FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def save_status(directory: Path, value: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / STATUS_FILE
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, target)


def notify_windows(title: str, message: str) -> None:
    """Show a Windows toast; silently skipped elsewhere or on failure."""
    if os.name != 'nt':
        return
    quote = lambda text: "'" + text.replace("'", "''") + "'"  # noqa: E731
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;"
        "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$n=$t.GetElementsByTagName('text');"
        f"$n.Item(0).AppendChild($t.CreateTextNode({quote(title)}))>$null;"
        f"$n.Item(1).AppendChild($t.CreateTextNode({quote(message)}))>$null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($t))"
    )
    try:
        subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                       capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        pass


def _signed_out(result: dict) -> list[str]:
    return [row['id'] for row in result['targets']
            if row.get('id') in RELOGIN_SITES and row.get('state') == 'LOGIN_REQUIRED']


def _parse_time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _relogin(assistant, current: dict, previous: dict | None, now: datetime) -> tuple[dict, str | None]:
    """Run at most one capped login; returns (relogin record, message to notify or None)."""
    old = dict((previous or {}).get('relogin') or {})
    attempts = [stamp for stamp in old.get('attempts', [])
                if (moment := _parse_time(stamp)) is not None and now - moment < timedelta(hours=24)]
    record = {'attempts': attempts, 'blocked': old.get('blocked'),
              'notified': old.get('notified'), 'last': old.get('last')}
    lost = _signed_out(current)
    if not lost:
        # Only a proven sign-in (by this job or by hand) lifts a stop.  A pass
        # that could not reach the sites says nothing about the password.
        states = {row.get('id'): row.get('state') for row in current['targets']}
        if all(states.get(site) in SIGNED_IN for site in RELOGIN_SITES):
            record.update(blocked=None, notified=None)
        return record, None
    if record['blocked']:
        return record, None
    if len(attempts) >= RELOGIN_DAILY_LIMIT:
        if record['notified'] == 'LIMIT':
            return record, None
        record['notified'] = 'LIMIT'
        return record, f'24 小时内已自动重登 {RELOGIN_DAILY_LIMIT} 次，暂停自动重登；请手动登录。'
    record['attempts'] = attempts + [now.isoformat(timespec='seconds')]
    try:
        assistant.call('login', {})
    except Exception as error:  # noqa: BLE001 - recorded, never raised from the job
        code = _code(error)
        record['last'] = {'at': record['attempts'][-1], 'result': 'FAILED', 'error': code}
        if code in RELOGIN_STOP_CODES:
            record.update(blocked=code, notified=code)
            reason = '需要二次验证' if code == 'TWO_FACTOR_REQUIRED' else '本机凭据不可用或密码错误'
            return record, f'自动重登失败（{reason}），已停止自动重登；请手动登录一次。'
        return record, None  # transient (network etc.): the next pass may retry
    after = run_once(assistant)
    current['targets'] = after['targets']
    current['checked_at'] = after['checked_at']
    still = _signed_out(current)
    record['last'] = {'at': record['attempts'][-1], 'result': 'RESTORED' if not still else 'STILL_SIGNED_OUT',
                      'sites': lost}
    if still:
        if record['notified'] == 'STILL_SIGNED_OUT':
            return record, None
        record['notified'] = 'STILL_SIGNED_OUT'
        return record, '自动重登后 ' + '、'.join(NAMES.get(s, s) for s in still) + ' 仍未登录。'
    return record, None


def keepalive(assistant, *, directory: Path | None = None, notify: bool = False, relogin: bool = False,
              notifier: Callable[[str, str], None] = notify_windows,
              clock: Callable[[], datetime] | None = None) -> dict:
    directory = state_dir() if directory is None else directory
    previous = load_status(directory)
    current = run_once(assistant)
    message = None
    if relogin:
        now = clock() if clock else datetime.now().astimezone()
        current['relogin'], message = _relogin(assistant, current, previous, now)
    elif (previous or {}).get('relogin'):
        # A plain pass must not forget the login budget or a stop.
        current['relogin'] = previous['relogin']
    lost = newly_signed_out(previous, current)
    current['newly_signed_out'] = lost
    save_status(directory, current)
    if notify and message:
        notifier('Openthu：自动重登', message)
    elif notify and lost and not relogin:
        names = '、'.join(NAMES.get(site, site) for site in lost)
        notifier('Openthu：登录已失效', f'{names} 需要重新登录（在 Claude 里说"登录清华"即可）。')
    return current


if __name__ == '__main__':  # pragma: no cover - manual entry
    sys.exit('use: python -m thu_assistant keepalive')
