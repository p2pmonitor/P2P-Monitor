"""
py/client_api.py — Detuks client local API (v3.2.0).

The client serves a small JSON API on 127.0.0.1 for the program that launched
it. The monitor uses it after every launch to
  1. switch on the client's Break Handler with "auto login on start",
  2. wait until the account is in game (scripts only start once logged in),
  3. start the script with the preset's profile — what switching it on in the
     client's plugin list does.
Once the script is running this module is done: P2P Master AI takes its own
breaks and logs itself back in. The Break Handler is only on for its auto
login — it must never take a break itself: its sleep window and keepLoggedIn
(which would log in during the script's own breaks) are switched off, and the
script is started with a break timer of a year.

How the API is switched on (see launcher._spawn): `--api-port 0` (the OS picks
a free port), `--api-info-file <home>/client-api.json` (the client writes the
port there once it listens) and a random DETUKS_API_TOKEN per launch. The
token is only ever kept in memory and in the launched client's environment —
never logged, never saved, never shown in a command preview.

Starting the script does not press Start on its GUI — the watcher's auto-click
does that as before.

Pure stdlib, no Tk. Nothing here raises to the caller.
"""
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request

INFO_FILE_NAME   = 'client-api.json'
TOKEN_ENV        = 'DETUKS_API_TOKEN'

INFO_TIMEOUT_SEC  = 180    # client boot: report a missing API after this long
LOGIN_WAIT_SEC    = 75     # client loaded: wait this long for the login
LOGGING_IN_SEC    = 180    # … or this long while the client is busy logging in
WATCH_MAX_SEC     = 3600   # … but keep waiting this long (slow update, login by hand)
START_WATCH_SEC   = 120    # after asking for a start: wait this long for it to run
CLOSE_WAIT_SEC    = 30     # after asking the client to close
POLL_SEC          = 3
MAX_FAILS         = 5      # consecutive unanswered calls → the client is gone

# The script's plugin id in the client ('Loading external plugin "p2p"').
# Looked up by script name first; this is only the fallback.
DEFAULT_SCRIPT_NAME = 'P2P Master AI'
DEFAULT_PLUGIN_ID   = 'p2p'

# Break Handler: on for its auto login only.
LOGIN_SETTINGS = {'enabled': True, 'autoLoginOnStart': True,
                  'sleepEnabled': False, 'keepLoggedIn': False}
_YEAR_MIN = 365 * 24 * 60
NO_BREAKS = {'thresholdFrom': _YEAR_MIN, 'thresholdTo': _YEAR_MIN,
             'breakFrom': 1, 'breakTo': 1}

# Game states in which the client has not finished loading yet.
_LOADING_STATES = ('', 'UNKNOWN', 'STARTING')

# Login answers that no retry can fix.
_DEAD_LOGINS = {'ACCOUNT_DISABLED': 'the account is disabled (banned)',
                'ACCOUNT_LOCKED':   'the account is locked'}
_DEAD_LOGIN_INDEX = 14     # the login screen's "account disabled" page


class ApiError(Exception):
    """The client answered with an error. code is its errorCode."""
    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code


class ClientApi:
    """One running client's API. Calls return the JSON body; they raise
    ApiError (the client refused) or OSError/ValueError (no usable answer)."""

    def __init__(self, port, token, timeout=5):
        self._base    = f'http://127.0.0.1:{int(port)}'
        self._token   = token
        self._timeout = timeout
        # Never through a system proxy — this is a loopback call with a token.
        self._opener  = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        req = urllib.request.Request(self._base + path, data=data, method=method)
        req.add_header('Authorization', f'Bearer {self._token}')
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        try:
            with self._opener.open(req, timeout=self._timeout) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read().decode('utf-8'))
                code, msg = d.get('errorCode') or f'http_{e.code}', d.get('message') or ''
            except Exception:
                code, msg = f'http_{e.code}', ''
            raise ApiError(code, msg) from None

    def state(self):
        return self._call('GET', '/v1/state')

    def plugins(self):
        return self._call('GET', '/v1/plugins').get('plugins') or []

    def start_plugin(self, plugin_id, args='', breaks=None):
        body = {}
        if args:
            body['args'] = args
        if breaks:
            body['breaks'] = breaks
        return self._call('POST', f'/v1/plugins/{plugin_id}/start', body)

    def set_breaks(self, plugin_id, breaks):
        return self._call('POST', f'/v1/plugins/{plugin_id}/breaks', breaks)

    def stop_plugin(self, plugin_id):
        return self._call('POST', f'/v1/plugins/{plugin_id}/stop', {})

    def enable_auto_login(self):
        """Apply LOGIN_SETTINGS (only what differs). Returns True if auto
        login was not fully on until now."""
        now = self._call('GET', '/v1/breakhandler')
        todo = {k: v for k, v in LOGIN_SETTINGS.items() if now.get(k) is not v}
        if todo:
            self._call('POST', '/v1/breakhandler', todo)
        return 'enabled' in todo or 'autoLoginOnStart' in todo

    def shutdown(self):
        return self._call('POST', '/v1/shutdown', {})


def find_script_plugin(plugins, script):
    """The plugin entry of 'script', by exact name (any case), then — for the
    default script — by its known plugin id. None when not listed."""
    want = (script or '').strip().lower()
    for p in plugins:
        if (p.get('name') or '').strip().lower() == want:
            return p
    if want == DEFAULT_SCRIPT_NAME.lower():
        for p in plugins:
            if (p.get('pluginId') or '').lower() == DEFAULT_PLUGIN_ID:
                return p
    return None


# ── Per-launch state ───────────────────────────────────────────────────────────
_lock    = threading.Lock()
_current = {}     # account -> token of its newest launch (older threads stop)
_problem = {}     # account -> (text, retry_can_help) for the newest launch


def prepare(home, account):
    """Set up one launch. Returns (info_file, token); a left-over info file
    from an earlier launch is removed so its port is never used."""
    info = os.path.join(home, INFO_FILE_NAME)
    try:
        os.remove(info)
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    with _lock:
        _current[account] = token
        _problem.pop(account, None)
    return info, token


def is_current(account, token):
    """False once the account has been launched again."""
    with _lock:
        return _current.get(account) == token


def last_problem(account):
    """(text, retry_can_help): why the newest launch has no running script
    yet. ('', True) when nothing is known to be wrong."""
    with _lock:
        return _problem.get(account, ('', True))


def _read_port(info_file):
    try:
        with open(info_file, encoding='utf-8') as f:
            port = int(json.load(f).get('port') or 0)
        return port if 0 < port < 65536 else 0
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def _wait_closed(api):
    """Ask the client to close; True once it has stopped answering."""
    try:
        api.shutdown()
    except ApiError:
        return False
    except (OSError, ValueError):
        pass       # closed before it answered
    deadline = time.monotonic() + CLOSE_WAIT_SEC
    while time.monotonic() < deadline:
        time.sleep(min(1, POLL_SEC))
        try:
            api.state()
        except ApiError:
            pass
        except (OSError, ValueError):
            return True
    return False


def run_launch(account, info_file, token, script, profile, log=None, dbg=None,
               relaunch=None):
    """Follow one launch: login, then start the script. Blocking — run it in a
    thread (watch_launch).

    relaunch: called after this client was closed because auto login had only
    just been switched on and did not take effect yet; it must open the client
    again. None = never close the client (it already is that second launch).

    Returns 'started' | 'running' (the script was already on) | 'relaunched' |
    'superseded' | 'unavailable' | 'failed'."""
    log = log or (lambda _m: None)
    dbg = dbg or (lambda _m: None)

    def superseded():
        return not is_current(account, token)

    def problem(text, retry=True):
        with _lock:
            if _current.get(account) == token:
                _problem[account] = (text, retry)

    # 1. The client publishes its port once it listens.
    began = time.monotonic()
    port, reported = 0, False
    while not port:
        if superseded():
            return 'superseded'
        if time.monotonic() - began > WATCH_MAX_SEC:
            return 'unavailable'
        if time.monotonic() - began > INFO_TIMEOUT_SEC and not reported:
            reported = True
            problem('the client\'s API did not come up (client not updated, or stuck loading)')
            log(f'❌ [{account}] The client\'s API did not come up — can\'t start {script}. '
                f'Is the Detuks client up to date?')
        port = _read_port(info_file)
        if not port:
            time.sleep(POLL_SEC)
    api = ClientApi(port, token)
    problem('')
    dbg(f'client API is up on port {port}')

    def no_breaks(plugin_id):
        try:
            api.set_breaks(plugin_id, NO_BREAKS)
        except (ApiError, OSError, ValueError) as e:
            dbg(f'break timer not set: {e}')

    just_enabled = False     # auto login was off until now
    login_set    = False
    loaded_at = asked_at = None
    login_failed = queued_logged = cleared = False
    fails = 0
    while True:
        if superseded():
            return 'superseded'
        try:
            if not login_set:
                just_enabled = api.enable_auto_login()
                login_set = True
                dbg('auto login on start: ' + ('switched on' if just_enabled else 'already on'))
            st     = api.state()
            plugin = find_script_plugin(api.plugins(), script)
            fails  = 0
        except ApiError as e:
            dbg(f'client API refused: {e.code} {e}')
            problem(f'the client refused a request ({e.code})')
            log(f'❌ [{account}] The client\'s API refused a request: {e.code} — {e}')
            return 'failed'
        except (OSError, ValueError, AttributeError) as e:
            fails += 1
            if fails >= MAX_FAILS:
                dbg(f'client API stopped answering: {e}')
                return 'unavailable'
            time.sleep(POLL_SEC)
            continue

        now = time.monotonic()
        if plugin and plugin.get('active'):
            if asked_at is None:
                dbg('script is already on')
                no_breaks(plugin.get('pluginId') or DEFAULT_PLUGIN_ID)
                return 'running'
            log(f'✅ [{account}] {script} started.')
            return 'started'

        game = (st.get('gameState') or '')
        if loaded_at is None and game not in _LOADING_STATES:
            loaded_at = now

        # Left on by an earlier session: the client would start it by itself,
        # without our profile. Cancel that once; step 3 starts it properly.
        if plugin and plugin.get('enabled') and asked_at is None and not cleared:
            cleared = True
            try:
                api.stop_plugin(plugin.get('pluginId') or DEFAULT_PLUGIN_ID)
            except (ApiError, OSError, ValueError) as e:
                dbg(f'cancel queued start: {e}')

        # 2. Asked for a start — wait for the script to run.
        if asked_at is not None:
            if plugin and plugin.get('enabled') and not queued_logged and now - asked_at > 10:
                queued_logged = True
                why = 'the client has queued the start (waiting for billing)'
                problem(why)
                log(f'⏳ [{account}] {script}: {why}.')
            if now - asked_at > START_WATCH_SEC:
                if not queued_logged:
                    problem('the client accepted the start but the script is not running')
                return 'failed'

        # 3. In game — start the script.
        elif st.get('account') or game == 'LOGGED_IN':
            if plugin is None:
                problem(f'{script} is not installed in this client')
                log(f'❌ [{account}] {script} is not in the client\'s plugin list.')
                return 'failed'
            pid = plugin.get('pluginId') or DEFAULT_PLUGIN_ID
            asked_at = now
            problem('')
            log(f'🔌 [{account}] Logged in — starting {script}'
                + (f' with profile {profile}' if profile else '') + '.')
            try:
                try:
                    api.start_plugin(pid, profile, NO_BREAKS)
                except ApiError as e:
                    if not e.code.startswith(('invalid_', 'unknown_')):
                        raise
                    # Nothing was applied — the break timer must be what it
                    # dislikes. Start without it rather than not at all.
                    log(f'⚠ [{account}] The client didn\'t accept the break timer ({e}) — its '
                        f'Break Handler may add breaks to the script\'s own.')
                    api.start_plugin(pid, profile)
            except ApiError as e:
                if e.code == 'already_active':
                    no_breaks(pid)
                else:
                    problem(f'the client refused to start it ({e.code}: {e})')
                    log(f'❌ [{account}] The client refused to start {script}: {e.code} — {e}')
                    return 'failed'
            except (OSError, ValueError) as e:
                dbg(f'start request got no usable answer: {e}')

        # 4. Not in game yet.
        elif loaded_at is not None:
            answer = st.get('loginResponse') or ''
            if answer in _DEAD_LOGINS or st.get('loginIndex') == _DEAD_LOGIN_INDEX:
                why = _DEAD_LOGINS.get(answer) or _DEAD_LOGINS['ACCOUNT_DISABLED']
                problem(why, retry=False)
                log(f'❌ [{account}] Can\'t log in — {why}.')
                return 'failed'
            waited = now - loaded_at
            limit  = LOGGING_IN_SEC if game == 'LOGGING_IN' else LOGIN_WAIT_SEC
            if waited > limit and not login_failed:
                if just_enabled and relaunch is not None:
                    log(f'🔄 [{account}] Auto login was only just switched on — '
                        f'restarting the client once so it takes effect.')
                    if _wait_closed(api) and not superseded():
                        relaunch()
                        return 'relaunched'
                login_failed = True
                said = (st.get('loginMessage') or '').strip()
                why = 'the account did not log in' + (f' — the client says: "{said}"' if said else '')
                problem(why)
                log(f'⚠ [{account}] {script} can\'t start yet: {why}.')
            if waited > WATCH_MAX_SEC:
                return 'failed'
        time.sleep(POLL_SEC)


def watch_launch(*args, dbg=None, **kw):
    """Run run_launch in a daemon thread."""
    def _run():
        try:
            res = run_launch(*args, dbg=dbg, **kw)
            if dbg:
                dbg(f'launch result: {res}')
        except Exception as e:
            if dbg:
                dbg(f'launch follow-up failed: {e!r}')
    t = threading.Thread(target=_run, daemon=True, name=f'client-api-{args[0]}')
    t.start()
    return t
