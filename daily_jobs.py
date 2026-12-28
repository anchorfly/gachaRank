"""Realtime runner's independent watchdog for the two daily workflows."""
from datetime import datetime, timedelta, timezone
import os
import threading
import time

import requests

TZ = timezone(timedelta(hours=8))
PAGES = 'https://anchorfly.github.io/gachaRank/'
LIVE = 'https://gacharank.onrender.com/live/'
JOBS = {'pages.yml': 10, 'archive-hourly.yml': 40}


def target(now, name):
    return now.replace(hour=1, minute=JOBS[name], second=0, microsecond=0)


def ensure_run(session, repo, name, start, now):
    """Return seconds until the next check, or None if done for today."""
    url = f'https://api.github.com/repos/{repo}/actions/workflows/{name}'
    since = start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    response = session.get(url + '/runs', params={
        'branch': 'main', 'created': '>=' + since, 'per_page': 30
    }, timeout=(5, 12))
    response.raise_for_status()
    runs = response.json()['workflow_runs']
    if any(r['conclusion'] == 'success' for r in runs):
        return None
    if any(r['status'] != 'completed' for r in runs):
        return 180
    if sum(r['event'] == 'workflow_dispatch' for r in runs) >= 3:
        print(f'[daily] {name} reached retry limit', flush=True)
        return None
    if runs:
        last = max(datetime.fromisoformat(r['updated_at'].replace('Z', '+00:00')) for r in runs)
        if now - last < timedelta(minutes=15):
            return 300
    response = session.post(url + '/dispatches', json={'ref': 'main', 'inputs': {'daily': 'true'}},
                            timeout=(5, 15), allow_redirects=False)
    if response.status_code not in (200, 201, 204):
        raise RuntimeError(f'workflow dispatch HTTP {response.status_code}')
    print(f'[daily] queued {name} at {now.isoformat()}', flush=True)
    return 180


def watch(repo, token):
    # 独立于排名任务的限流等待。凭据只用于固定的 GitHub API 地址。
    with requests.Session() as session:
        session.headers.update(Authorization='Bearer ' + token)
        next_check = {}
        while True:
            now = datetime.now(TZ)
            for name in JOBS:
                start = target(now, name)
                if now < next_check.get(name, start):
                    continue
                try:
                    delay = ensure_run(session, repo, name, start, now)
                except Exception as exc:
                    print(f'[daily] {name} failed ({type(exc).__name__})', flush=True)
                    delay = 300
                tomorrow = start + timedelta(days=1)
                next_check[name] = tomorrow if delay is None else min(
                    tomorrow, now + timedelta(seconds=delay))
            time.sleep(30)


def start_watch():
    token = os.environ.pop('DAILY_ACTIONS_TOKEN', '')
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    if token and repo and os.environ.get('GITHUB_REF') == 'refs/heads/main':
        threading.Thread(target=watch, args=(repo, token), daemon=True).start()


def fresh_source(base, now):
    from rank_io import has_ranks, is_timestamp
    try:
        r = requests.get(base + 'data.json', params={'ts': int(now.timestamp())},
                         timeout=(5, 15), headers={'Cache-Control': 'no-cache'})
        r.raise_for_status()
        data = r.json()
        stamp = data.get('full_ts')
        return (has_ranks(data) and is_timestamp(stamp)
                and target(now, 'pages.yml').timestamp() <= stamp <= now.timestamp() + 60)
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return False


if __name__ == '__main__':
    skip = fresh_source(PAGES, datetime.now(TZ))
    print('Daily Pages snapshot already published' if skip else 'Daily Pages snapshot needed')
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        print('skip=' + str(skip).lower(), file=output)
