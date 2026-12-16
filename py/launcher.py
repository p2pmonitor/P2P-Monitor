"""
py/launcher.py — Safe Detuks client account launcher backend for P2P Monitor v3.2.0

Owns all high-level account launch logic:
  - Preset lookup and command building
  - Safe launch (fresh) and relaunch (close existing → wait → launch)
  - PID discovery and validation via window title (never by generic process name)
  - Runtime PID state cache at ~/.p2p_monitor/launcher_state.json
  - Structured LaunchResult for UI and Discord consumption

Safety contract:
  - NEVER kills by generic process name (no "java.exe", no client-name wildcard)
  - Only closes a process that provably belongs to the account:
      1. its window title is 'OsRift - V… - <account>' with the account matching
         EXACTLY (case-sensitive) — platform_ops.title_matches_account(); or
      2. no such window exists and the process was started on that account's own
         home folder — close_unseen_client() (v3.2.0: a client that never
         finished loading or never logged in has no window naming the account).
  - Ambiguous matches (multiple windows, or saved PID but no window) → refuse with explanation
  - Saved PID state is always validated/re-discovered before use; it is a cache, not truth

Platform support:
  - Linux:   xdotool window lookup + getwindowpid
  - Windows: EnumWindows title match + GetWindowThreadProcessId
  Both paths live in py/platform_ops.py; this module only calls those helpers.
"""

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from py.util import write_debug_entry
from pathlib import Path
from typing import Optional

# Lazy import — platform_ops is available whenever the app runs.
# We import at call time in helpers to avoid circular import issues during testing.

# ── Monitor-initiated relaunch suppress window ─────────────────────────────────
# When the monitor closes a client (via relaunch_account), the resulting
# script-stop log line (Finished onExit) would normally trigger auto-restart.
# These helpers let the watcher skip that spurious re-trigger.

_relaunch_suppress: dict = {}          # account → suppress_until epoch timestamp
_relaunch_suppress_lock = threading.Lock()


def set_relaunch_suppress(account: str, duration_secs: float = 300.0) -> None:
    """
    Mark 'account' as having a monitor-initiated relaunch in progress.
    Auto-restart will be suppressed for 'duration_secs' seconds (default 5 minutes).
    Called by relaunch_account() immediately before terminate_process_tree().
    """
    with _relaunch_suppress_lock:
        _relaunch_suppress[account] = time.time() + duration_secs


def is_relaunch_suppressed(account: str) -> bool:
    """Return True if 'account' is within a monitor-initiated relaunch suppress window."""
    with _relaunch_suppress_lock:
        return time.time() < _relaunch_suppress.get(account, 0.0)


# ── State file ─────────────────────────────────────────────────────────────────

_STATE_FILE = Path.home() / '.p2p_monitor' / 'launcher_state.json'


def _load_pid_state() -> dict:
    """Load account→PID mapping from launcher_state.json. Returns {} on any error."""
    try:
        if _STATE_FILE.exists():
            return json.loads(_STATE_FILE.read_text())
    except Exception:
        pass
    return {}


def _save_pid_state(state: dict) -> None:
    """Write account→PID mapping to launcher_state.json. Fails silently."""
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception:
        pass


def _set_pid(account: str, pid: Optional[int]) -> None:
    """Update a single account's PID entry in the state file."""
    state = _load_pid_state()
    if pid is None:
        state.pop(account, None)
    else:
        state[account] = pid
    _save_pid_state(state)


def _get_pid(account: str) -> Optional[int]:
    """Return the saved PID for an account, or None."""
    return _load_pid_state().get(account)


# ── Persisted window geometry (per account) ────────────────────────────────────
# Last known-good client window geometry per account, saved to disk so a
# delayed relaunch (break-end relaunch, retry after failure, or a relaunch
# after the monitor itself restarted) can still restore the window to where
# the user had it — the in-memory capture in relaunch_account() only survives
# within a single close→relaunch cycle. Saved geometry is a FALLBACK: a live
# capture taken just before closing always wins. A missing/invalid saved
# geometry simply means the existing default placement is used, and a good
# saved geometry is never overwritten with null/empty data.

# ── Per-account window cache (v2.2.1) ─────────────────────────────────────────
# account -> (window_id, pid). In-memory only — window IDs are not stable
# across X/session restarts, and a fresh discovery per monitor session is
# cheap. Every capture verifies the cached window by asking THAT window for
# its PID (a direct handle query, no enumeration) and comparing against the
# cached PID — ownership by PID, not by title, so title transients and
# busy-server enumeration failures stop causing missed screenshots.
_window_cache      = {}
_window_cache_lock = threading.Lock()


def get_account_window(account):
    """Return cached (window_id, pid) for account, or None."""
    with _window_cache_lock:
        return _window_cache.get(account)


def set_account_window(account, window_id, pid):
    """Cache the verified (window_id, pid) pair for account."""
    if not account or not window_id or not pid:
        return
    with _window_cache_lock:
        _window_cache[account] = (str(window_id), int(pid))


def clear_account_window(account):
    """Drop the cached window for account (stale handle / client restart)."""
    with _window_cache_lock:
        _window_cache.pop(account, None)


_GEOMETRY_FILE = Path.home() / '.p2p_monitor' / 'window_geometry.json'
_geometry_lock = threading.Lock()


def _load_geometry_state() -> dict:
    try:
        if _GEOMETRY_FILE.exists():
            data = json.loads(_GEOMETRY_FILE.read_text())
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_account_geometry(account: str, geom) -> None:
    """Persist (x, y, w, h) for an account. Silently ignores None/invalid
    geometry — never clobbers a previously-saved good value with bad data."""
    if not _geometry_is_sane(geom):
        return
    x, y, w, h = geom
    with _geometry_lock:
        state = _load_geometry_state()
        state[account] = {'x': int(x), 'y': int(y), 'w': int(w), 'h': int(h),
                          'ts': time.time()}
        try:
            _GEOMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
            _GEOMETRY_FILE.write_text(json.dumps(state, indent=2))
        except Exception:
            pass


def get_saved_account_geometry(account: str):
    """Return the persisted (x, y, w, h) for an account, or None. The value
    is re-validated on read; off-screen/invalid data returns None so callers
    fall back to default placement rather than guessing."""
    try:
        e = _load_geometry_state().get(account)
        if not isinstance(e, dict):
            return None
        geom = (e.get('x'), e.get('y'), e.get('w'), e.get('h'))
        if not all(isinstance(v, (int, float)) for v in geom):
            return None
        geom = tuple(int(v) for v in geom)
        return geom if _geometry_is_sane(geom) else None
    except Exception:
        return None


_geometry_sweep_in_flight = threading.Event()


def persist_running_geometries(cfg: dict, accounts) -> None:
    """Best-effort sweep: capture and persist the current window geometry of
    every running, non-minimized client. Called periodically by the watcher
    and once at monitor shutdown, so manual window moves are remembered.
    Guarded so overlapping sweeps never stack."""
    if _geometry_sweep_in_flight.is_set():
        return
    _geometry_sweep_in_flight.set()
    try:
        from py.platform_ops import (get_window_geometry_for_restore,
                                     is_window_minimized)
        from py.platform_ops import get_pid_for_window
        for account in list(accounts or []):
            # Cache-first (v2.2.1): verify the cached window by direct PID
            # query — no enumeration. Full discovery only on cache miss, so
            # this sweep no longer issues per-account window searches every
            # 2 minutes (they collided with screenshot captures on a busy
            # X server and multiplied transient lookup failures).
            wid = None
            cached = get_account_window(account)
            if cached:
                c_wid, c_pid = cached
                if get_pid_for_window(c_wid) == c_pid:
                    wid = c_wid
                else:
                    clear_account_window(account)
            if wid is None:
                try:
                    result = discover_account_process(account)
                except Exception:
                    continue
                if not result:
                    continue
                wid = result.get('window_id')
                if not wid:
                    continue
                if result.get('pid'):
                    set_account_window(account, wid, result['pid'])
            try:
                if is_window_minimized(wid):
                    continue
                geom = get_window_geometry_for_restore(wid)
                if geom:
                    save_account_geometry(account, geom)
            except Exception:
                continue
    finally:
        _geometry_sweep_in_flight.clear()


# ── Public PID cache API (used by watcher, screenshot callback) ────────────────

def get_account_pid(account: str) -> Optional[int]:
    """Return the cached PID for account, or None. Never raises."""
    try:
        return _get_pid(account)
    except Exception:
        return None


def set_account_pid(account: str, pid: Optional[int]) -> None:
    """Write (or clear) the cached PID for account. Never raises."""
    try:
        _set_pid(account, pid)
    except Exception:
        pass


# ── Result type ────────────────────────────────────────────────────────────────

@dataclass
class LaunchResult:
    """
    Structured result returned by all launcher functions.

    Fields:
        ok       — True if the operation succeeded (launched or relaunched)
        account  — account name this result is for
        action   — one of: 'launched', 'relaunched', 'skipped', 'failed'
        message  — human-readable detail for UI/Discord display
        pid      — immediate Popen PID (not the confirmed client PID — that
                   is discovered asynchronously in a background thread)
        details  — optional dict of extra metadata
    """
    ok:      bool
    account: str
    action:  str   # 'launched' | 'relaunched' | 'skipped' | 'failed' | 'queued'
    message: str
    pid:     Optional[int] = None
    details: Optional[dict] = field(default=None)


# ── Preset helpers ─────────────────────────────────────────────────────────────

def list_presets(cfg: dict) -> list:
    """Return the list of launcher preset dicts from config."""
    return cfg.get('launcher_presets', [])


def find_preset(cfg: dict, account: str) -> Optional[dict]:
    """
    Find a launcher preset by account name (case-insensitive).
    Returns the preset dict, or None if not found.
    """
    needle = account.strip().lower()
    for p in list_presets(cfg):
        if p.get('account', '').strip().lower() == needle:
            return p
    return None


# ── Command builder ────────────────────────────────────────────────────────────

# Preset fields of the DreamBot era (v2.x). Any preset still carrying one of
# these is migrated once by migrate_launcher_config() — see v3.0.0 CHANGELOG.
_LEGACY_PRESET_KEYS = ('mem', 'covert', 'nofresh', 'fresh', 'menu_manipulation',
                       'no_click_walk', 'world', 'params', 'proxy')

DEFAULT_SCRIPT         = 'P2P Master AI'
DEFAULT_SCRIPT_PROFILE = 'Default'


def migrate_preset(p: dict) -> dict:
    """
    Convert a v2.x DreamBot preset to the v3.0.0 Detuks shape.

      account            kept as-is (it becomes --jl-account; case-sensitive)
      script             kept (default 'P2P Master AI')
      params             -> script_profile, default 'Default'
      proxy, mem, covert, nofresh, fresh, menu_manipulation, no_click_walk,
      world              dropped — DreamBot-only, no Detuks equivalent
      custom             dropped — it held DreamBot CLI flags that would be
                         passed straight to the new client and break it
    Already-migrated presets are returned unchanged (as a copy).
    """
    if not any(k in p for k in _LEGACY_PRESET_KEYS):
        return dict(p)
    return {
        'account':            (p.get('account') or '').strip(),
        'script':             (p.get('script') or '').strip() or DEFAULT_SCRIPT,
        'script_profile':     (p.get('script_profile') or p.get('params') or '').strip()
                              or DEFAULT_SCRIPT_PROFILE,
        'software_rendering': bool(p.get('software_rendering', False)),
        'rl_properties':      (p.get('rl_properties') or '').strip(),
        'custom':             '',
    }


def migrate_launcher_config(cfg: dict) -> int:
    """Migrate every legacy preset in cfg in place. Returns how many changed."""
    presets = cfg.get('launcher_presets', [])
    if not isinstance(presets, list):
        return 0
    changed = 0
    out = []
    for p in presets:
        if isinstance(p, dict) and any(k in p for k in _LEGACY_PRESET_KEYS):
            out.append(migrate_preset(p))
            changed += 1
        else:
            out.append(p)
    if changed:
        cfg['launcher_presets'] = out
    return changed


def build_command(launcher_path: str, preset: dict,
                  api_info_file: Optional[str] = None) -> list:
    """
    Build the Detuks launcher command (argv list) from a preset.

        <launcher> launch --jl-account <Account> [--software-rendering]
                   [--rl-properties <file>]
                   [--api-port 0 --api-info-file <file>]   (monitor launches only)
                   [-- custom...]

    The script and its profile are not part of the command (v3.2.0: the
    client no longer starts a script before the account is logged in) — the
    monitor starts it through the client's API, see py/client_api.py.

    <launcher> is the Detuks Client AppImage on Linux or launcher.exe on
    Windows — both take the same `launch` sub-command. Options before `--`
    belong to the launcher; everything after `--` is passed to the client.

    The command is an argv LIST and is spawned without a shell, so an
    account name with spaces always arrives as ONE argument — the exact
    equivalent of typing it in quotes. Literal quote characters must never be
    added to the value itself (the launcher would receive them as part of the
    name). Use format_command() for a copy-pasteable, correctly quoted string.

    Shared by the Launcher tab preview, the launcher backend, and tests.
    """
    cmd = [launcher_path, 'launch']

    account = (preset.get('account') or '').strip()
    if account:
        cmd += ['--jl-account', account]

    if preset.get('software_rendering'):
        cmd.append('--software-rendering')

    rl = (preset.get('rl_properties') or '').strip()
    if rl:
        cmd += ['--rl-properties', rl]

    if api_info_file:      # client's local API, see py/client_api.py (v3.2.0)
        cmd += ['--api-port', '0', '--api-info-file', api_info_file]

    client_args = []
    custom = (preset.get('custom') or '').strip()
    if custom:
        try:
            client_args += shlex.split(custom)
        except ValueError:
            client_args.append(custom)

    if client_args:
        cmd += ['--'] + client_args
    return cmd


def format_command(cmd: list, home: Optional[str] = None) -> str:
    """Render an argv list as a copy-pasteable command line for THIS
    platform: double-quoted cmd.exe style on Windows, POSIX shell quoting on
    Linux. With a per-account home (v3.1.0) the JAVA_TOOL_OPTIONS setting is
    included so the copied command behaves exactly like the monitor's launch.
    Display only — launching always uses the list plus an env dict."""
    if sys.platform == 'win32':
        line = subprocess.list2cmdline(cmd)
        if home:
            return f'set "JAVA_TOOL_OPTIONS={java_home_option(home)}" && {line}'
        return line
    line = shlex.join(cmd)
    if home:
        return f'JAVA_TOOL_OPTIONS={shlex.quote(java_home_option(home))} {line}'
    return line


# ── Per-account Detuks homes (v3.1.0) ─────────────────────────────────────────
# The Detuks client keeps its settings, script profiles AND log under the Java
# user home: <home>/.detuksosrs (logs in <home>/.detuksosrs/logs/client.log).
# Every account the monitor launches gets its own user.home (JAVA_TOOL_OPTIONS,
# read by the client's JVM at startup), so each account writes its own
# client.log — per-account monitoring exactly like the DreamBot era. A new
# home is seeded with a copy of the user's existing .detuksosrs (minus logs),
# so all client settings, plugins and script profiles carry over.
JAVA_TOOL_OPTIONS = 'JAVA_TOOL_OPTIONS'
DETUKS_DIR_NAME = '.detuksosrs'
HOME_LOGS_SUBPATH = (DETUKS_DIR_NAME, 'logs')
P2P_PROFILE_SUBPATH = (DETUKS_DIR_NAME, 'P2P_Master_AI')
_FOLDER_BAD_CHARS = set('<>:"/\\|?*')


def default_homes_root() -> str:
    """%USERPROFILE%\\DetuksHomes on Windows, ~/DetuksHomes on Linux."""
    return str(Path.home() / 'DetuksHomes')


def default_main_detuks_folder() -> str:
    """The client's normal .detuksosrs: %USERPROFILE%\\.detuksosrs on Windows;
    inside the Detuks wine prefix on Linux. '' when not found."""
    cands = [Path.home() / DETUKS_DIR_NAME]
    if sys.platform != 'win32':
        try:
            import getpass
            user = getpass.getuser()
        except Exception:
            user = ''
        users = (Path.home() / '.local' / 'share' / 'detuks-client' / 'wineprefix'
                 / 'drive_c' / 'users')
        if user:
            cands.insert(0, users / user / DETUKS_DIR_NAME)
        try:
            cands += sorted(users.glob(f'*/{DETUKS_DIR_NAME}'))
        except Exception:
            pass
    for c in cands:
        if c.is_dir():
            return str(c)
    return ''


def main_detuks_folder(cfg: dict) -> str:
    """The .detuksosrs new homes are copied from: the configured one, else
    the auto-detected default ('' if none)."""
    own = (cfg.get('detuks_main_folder') or '').strip()
    return os.path.normpath(os.path.expanduser(own)) if own else default_main_detuks_folder()


def migrate_main_folder(cfg: dict) -> bool:
    """v3.1.0: the old 'Detuks Logs Folder' (<home>/.detuksosrs/logs) becomes
    the copy source <home>/.detuksosrs; shared-log settings are dropped.
    Returns True if cfg changed."""
    changed = False
    old = (cfg.get('logs_root') or '').strip()
    if old and not (cfg.get('detuks_main_folder') or '').strip():
        p = Path(os.path.normpath(old))
        if p.name.lower() == 'logs' and p.parent.name.lower() == DETUKS_DIR_NAME:
            cfg['detuks_main_folder'] = str(p.parent)
        elif p.name.lower() == DETUKS_DIR_NAME:
            cfg['detuks_main_folder'] = str(p)
    for k in ('logs_root', 'log_account', 'detuks_homes_enabled'):
        if k in cfg:
            cfg.pop(k, None)
            changed = True
    return changed


def home_folder_name(account: str) -> str:
    """Folder name for an account's home: whitespace → '_', characters that
    are invalid in Windows file names → '_'. JAVA_TOOL_OPTIONS splits on
    whitespace, so a home path must never contain a space."""
    out = []
    for ch in (account or '').strip():
        out.append('_' if (ch.isspace() or ch in _FOLDER_BAD_CHARS or ord(ch) < 32) else ch)
    name = ''.join(out).strip('. ')
    return name or 'account'


def account_home(cfg: dict, preset: Optional[dict]) -> Optional[str]:
    """The Java home folder for a preset (None without a preset). A preset's
    own 'home_dir' overrides <homes root>/<folder name>."""
    if not preset:
        return None
    own = (preset.get('home_dir') or '').strip()
    if own:
        return os.path.normpath(os.path.expanduser(own))
    root = (cfg.get('detuks_homes_root') or '').strip() or default_homes_root()
    return os.path.normpath(os.path.join(os.path.expanduser(root),
                                         home_folder_name(preset.get('account', ''))))


def home_logs_dir(home: str) -> str:
    """Where an account home's client.log lives: <home>/.detuksosrs/logs.
    Also accepts <home>/logs, should a client build ever write there — the
    first of the two that holds a client log wins."""
    expected = os.path.join(home, *HOME_LOGS_SUBPATH)
    try:
        from py.config import folder_has_client_logs
        for cand in (expected, os.path.join(home, 'logs')):
            if os.path.isdir(cand) and folder_has_client_logs(Path(cand)):
                return cand
    except Exception:
        pass
    return expected


def home_profiles_dir(home: str) -> str:
    return os.path.join(home, *P2P_PROFILE_SUBPATH)


def account_home_logs(cfg: dict) -> dict:
    """{account: logs dir} for every launcher preset."""
    out = {}
    for p in list_presets(cfg):
        acct = (p.get('account') or '').strip()
        h = account_home(cfg, p)
        if acct and h:
            out[acct] = home_logs_dir(h)
    return out


def java_home_option(home: str) -> str:
    return f'-Duser.home={home}'


def validate_home(home: str) -> str:
    """'' when the home path is usable, else the reason it is not."""
    if any(ch.isspace() for ch in home):
        return (f'Detuks home path contains a space: {home!r} — JAVA_TOOL_OPTIONS '
                f'cannot pass it. Choose a homes folder without spaces (Launcher tab).')
    return ''


def launch_env(home: Optional[str]) -> Optional[dict]:
    """Environment for the launcher process: the current environment with
    -Duser.home=<home> appended to JAVA_TOOL_OPTIONS (existing options kept).
    None (inherit unchanged) when there is no per-account home."""
    if not home:
        return None
    env = dict(os.environ)
    prev = (env.get(JAVA_TOOL_OPTIONS) or '').strip()
    opt = java_home_option(home)
    env[JAVA_TOOL_OPTIONS] = f'{prev} {opt}'.strip() if prev else opt
    return env


_SEED_SKIP_DIRS = {'logs'}


def _seed_ignore(src_dir, names):
    """Skip the log folder and the client's own detuks-client.log* files at
    the top level of .detuksosrs — a new home starts with fresh logs."""
    if os.path.normpath(src_dir) != os.path.normpath(_seed_ignore.root):
        return []
    return [n for n in names
            if n.lower() in _SEED_SKIP_DIRS or n.lower().startswith('detuks-client.log')]


def seed_home(cfg: dict, home: str, account: str = '', log_fn=None) -> str:
    """Give a new account home a copy of the user's existing .detuksosrs
    (everything except logs/ and detuks-client.log*), so client settings,
    plugins and script profiles carry over. Only when the home has no
    .detuksosrs yet — never overwrites. Copies into a temporary folder and
    renames it into place, so an interrupted copy never leaves a half home.
    Returns '' on success / nothing to do, else a warning (launch continues:
    the client simply starts with default settings)."""
    import shutil
    dst = Path(home) / DETUKS_DIR_NAME
    if dst.exists():
        return ''
    src = main_detuks_folder(cfg)
    if not src or not os.path.isdir(src):
        return ('No Detuks folder to copy settings from (Launcher tab → "Copy new homes '
                'from") — this account starts with default client settings.')
    if os.path.normpath(src) == os.path.normpath(str(dst)):
        return ''
    tmp = Path(home) / (DETUKS_DIR_NAME + '.partial')
    try:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        Path(home).mkdir(parents=True, exist_ok=True)
        if log_fn:
            log_fn(f'📦 [{account}] New Detuks home — copying settings from {src} …')
        _seed_ignore.root = src
        t0 = time.time()
        shutil.copytree(src, str(tmp), ignore=_seed_ignore)
        os.replace(str(tmp), str(dst))
        if log_fn:
            log_fn(f'📦 [{account}] Home ready: {home} ({time.time() - t0:.1f}s)')
        return ''
    except Exception as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return (f'Copying Detuks settings into {home} failed ({exc}) — this account '
                f'starts with default client settings.')


def missing_profile_warning(cfg: dict, preset: dict) -> str:
    """'' unless the preset's script profile is missing from its home."""
    home = account_home(cfg, preset)
    prof = (preset.get('script_profile') or '').strip()
    if not home or not prof:
        return ''
    if os.path.isfile(os.path.join(home_profiles_dir(home), prof + '.p2p')):
        return ''
    return (f'Script profile "{prof}" was not found in this account\'s home '
            f'({home_profiles_dir(home)}) — the script will use default settings.')


# ── Process discovery ──────────────────────────────────────────────────────────

def discover_account_process(account: str) -> Optional[dict]:
    """
    Locate a running client window for 'account' and resolve its PID.

    Returns:
        dict with keys 'window_id' and 'pid' — exactly one window found
        None                                  — no window found

    Raises:
        ValueError — multiple windows matched (ambiguous; caller must refuse)

    Delegates to platform_ops.find_account_window_and_pid which raises ValueError
    on ambiguity. This module propagates that exception upward.
    """
    from py.platform_ops import find_account_window_and_pid
    return find_account_window_and_pid(account)  # None or dict; raises ValueError if ambiguous


def _discover_with_timeout(account: str, timeout: int = 30, poll: int = 2) -> Optional[dict]:
    """
    Poll for the real client window PID, with a timeout.
    Returns the dict from discover_account_process, or None if not found in time.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = discover_account_process(account)
            if result and result.get('pid'):
                return result
        except ValueError:
            pass  # ambiguous — keep polling
        time.sleep(poll)
    return None


# ── Low-level launch ───────────────────────────────────────────────────────────

_LAUNCHER_OUT_DIR = Path.home() / '.p2p_monitor' / 'launcher_output'
_LAUNCHER_EXIT_WAIT = 300   # seconds to wait for the launcher to hand off


def launcher_output_file(account: str) -> Path:
    return _LAUNCHER_OUT_DIR / f'{home_folder_name(account)}.log'


def _launcher_error_lines(text: str, limit: int = 3) -> list:
    """The useful part of the launcher's output: lines starting with 'error'
    first (the Detuks launcher prints e.g. "error: unexpected argument …"),
    else the last non-empty lines."""
    lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]
    errs = [ln for ln in lines if ln.lower().startswith('error')]
    return (errs or lines)[-limit:]


def _popen(cmd: list, env: Optional[dict] = None, account: str = '',
           log_fn=None) -> int:
    """
    Spawn the Detuks launcher subprocess. Returns the immediate Popen PID.
    Suppresses console windows on Windows.

    v3.1.0: the launcher's own output (it reports problems such as an unknown
    account or a bad option only by printing them) is written to
    ~/.p2p_monitor/launcher_output/<account>.log, overwritten per launch.
    If the launcher exits with an error, its error lines are posted to the
    Event Log through log_fn. Falls back to discarding output if the file
    cannot be opened.
    """
    out = None
    if account:
        try:
            _LAUNCHER_OUT_DIR.mkdir(parents=True, exist_ok=True)
            out = open(launcher_output_file(account), 'w', encoding='utf-8', errors='replace')
        except Exception:
            out = None
    kwargs = dict(
        stdout=out if out else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if out else subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    if env is not None:
        kwargs['env'] = env
    if sys.platform == 'win32':
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    finally:
        if out:
            out.close()   # the child keeps its own handle
    if account and out:
        threading.Thread(target=_watch_launcher_exit, args=(proc, account, log_fn),
                         daemon=True, name=f'launcher-exit-{account}').start()
    return proc.pid


def _watch_launcher_exit(proc, account: str, log_fn) -> None:
    """Report a launcher that exits with an error (non-zero code)."""
    try:
        code = proc.wait(timeout=_LAUNCHER_EXIT_WAIT)
    except Exception:
        return   # still running after 5 min (or wait failed) — nothing to report
    if code == 0:
        return
    try:
        text = launcher_output_file(account).read_text(encoding='utf-8', errors='replace')
    except Exception:
        text = ''
    lines = _launcher_error_lines(text)
    msg = ' | '.join(lines) if lines else 'no output'
    write_debug_entry('launcher', {'account': account, 'exit_code': code, 'output_tail': lines})
    if '--api-' in msg:
        msg += ' — this Detuks client is too old for P2P Monitor, please update it.'
    if log_fn:
        log_fn(f'❌ [{account}] Launcher exited with code {code}: {msg}')


def _spawn(cfg: dict, account: str, preset: dict, launcher: str, log_fn,
           verb: str = 'Launching', debug_only: bool = False,
           login_retry: bool = True) -> int:
    """Build the command (+ per-account home env), log it, spawn it.
    Raises on failure (callers turn that into a LaunchResult).
    login_retry: the client may be restarted once if auto login was off."""
    def _out(msg):
        if debug_only:
            write_debug_entry('launcher', {'account': account, 'msg': msg})
            if not (cfg and cfg.get('debug', False)):
                return
        if log_fn:
            log_fn(msg)

    home = account_home(cfg, preset)
    if home:
        bad = validate_home(home)
        if bad:
            raise RuntimeError(bad)
        os.makedirs(home, exist_ok=True)
        seed_warn = seed_home(cfg, home, account, log_fn)
        if seed_warn and log_fn:
            log_fn(f'⚠ [{account}] {seed_warn}')
        warn = missing_profile_warning(cfg, preset)
        if warn and log_fn:
            log_fn(f'⚠ [{account}] {warn}')
    if not home:
        raise RuntimeError('no home folder for this account')

    # The client's API logs the account in and starts the script (v3.2.0).
    from py import client_api
    info_file, token = client_api.prepare(home, account)
    env = launch_env(home)
    env[client_api.TOKEN_ENV] = token
    cmd = build_command(launcher, preset, info_file)
    _out(f'🚀 [{account}] {verb}: {format_command(cmd, home)}')
    pid = _popen(cmd, env=env, account=account, log_fn=log_fn)

    def _again():
        time.sleep(10)     # same close→launch gap as a relaunch
        if not client_api.is_current(account, token):
            return         # launched again in the meantime
        _spawn(cfg, account, preset, launcher, log_fn, 'Restarting', debug_only,
               login_retry=False)

    client_api.watch_launch(
        account, info_file, token,
        (preset.get('script') or '').strip() or DEFAULT_SCRIPT,
        (preset.get('script_profile') or '').strip(), log=log_fn,
        dbg=lambda m: write_debug_entry('client_api', {'account': account, 'msg': m}),
        relaunch=_again if login_retry else None)
    return pid


def close_unseen_client(cfg: dict, account: str, log_fn=None) -> bool:
    """
    Close this account's client when it is running without a window that names
    the account — it never finished loading (e.g. game servers down) or never
    logged in. Without this, every relaunch attempt would open one more client
    next to it. Returns True if something was closed.

    Call only after the window lookup found nothing. Ownership is proven by
    the account's own home folder (find_client_processes_by_home); refused if
    two presets share that home.
    """
    preset = find_preset(cfg, account)
    home = account_home(cfg, preset)
    if not home:
        return False
    same = [p for p in list_presets(cfg)
            if os.path.normcase(account_home(cfg, p) or '') == os.path.normcase(home)]
    if len(same) != 1:
        return False
    from py.platform_ops import find_client_processes_by_home, terminate_process_tree
    pids = find_client_processes_by_home(home)
    if not pids:
        return False
    if log_fn:
        log_fn(f'🔴 [{account}] Closing a client that never finished loading or logging in '
               f'(found by the account\'s home folder).')
    write_debug_entry('launcher', {'account': account, 'msg': 'closing unseen client', 'pids': pids})
    _set_pid(account, None)
    clear_account_window(account)
    set_relaunch_suppress(account, duration_secs=300.0)
    for pid in pids:
        try:
            terminate_process_tree(pid, timeout=10)
        except Exception as exc:
            write_debug_entry('launcher', {'account': account, 'msg': f'terminate {pid} raised: {exc}'})
    return True


def validate_launcher_path(cfg: dict) -> 'tuple[Optional[str], str]':
    """
    Return (path, '') when the configured Detuks launcher can be run, else
    (None, reason). Linux additionally requires the execute bit — a freshly
    downloaded AppImage is not executable until `chmod +x`.
    """
    path = (cfg.get('launcher_path') or '').strip()
    if not path:
        return None, 'Detuks launcher path is not set (Launcher tab).'
    if not os.path.isfile(path):
        return None, f'Detuks launcher not found at: {path!r}'
    if sys.platform != 'win32' and not os.access(path, os.X_OK):
        return None, (f'Detuks launcher is not executable: {path!r} — '
                      f'run: chmod +x {shlex.quote(path)}')
    return path, ''


# ── Background PID discovery and cache ────────────────────────────────────────

# ── Window-position restore (relaunch only — see relaunch_account) ─────────────

# The OSRS game canvas cannot render smaller than this (765x503) — real
# floor, not a guess. A captured size below this is known-impossible data
# (e.g. a bad read mid-minimize), not a legitimately small real window —
# see _size_is_plausible().
DREAMBOT_MIN_W = 765
DREAMBOT_MIN_H = 503


def _geometry_is_sane(geom) -> bool:
    """
    Conservative sanity check for a captured (x, y, w, h) tuple before ever
    trying to restore it. Deliberately simple rather than precisely
    multi-monitor-aware (e.g. exact virtual-desktop bounds) — the goal is
    only to catch clearly-broken values (a minimized window, a stale/bogus
    read, etc.), not to perfectly validate against every real monitor
    layout. When in doubt this returns False, and the caller's contract
    is to skip the restore and log why rather than guess a "clamped"
    position — see relaunch_account's docstring.
    """
    if not geom or len(geom) != 4:
        return False
    x, y, w, h = geom
    if w <= 0 or h <= 0 or w > 10000 or h > 10000:
        return False
    if x < -500 or y < -500 or x > 10000 or y > 10000:
        return False
    return True


_KNOWN_DPI_SCALE_BANDS = [
    (1.20, 1.30),   # 125%
    (1.45, 1.55),   # 150%
    (1.70, 1.80),   # 175%
    (1.95, 2.05),   # 200%
]


def _detect_dpi_scale_mismatch(requested_w, requested_h, actual_w, actual_h):
    """
    Pure math, no Win32 calls — testable in isolation.

    Returns the detected scale ratio (float) only if the actual-vs-
    requested size ratio clearly, consistently matches one of Windows'
    common DPI scale presets on *both* axes independently — a real DPI-
    scaling bug affects width and height uniformly, so if only one axis
    is off, that's a sign of something else (a different bug, or just
    DWM-shadow-inset-sized noise), not this, and this deliberately
    returns None rather than guess.

    Returns None if no band matches — meaning either the restore already
    landed correctly, or the mismatch (if any) doesn't look like DPI
    scaling at all. None is the conservative default; a corrective second
    SetWindowPos should only ever fire when this returns a real ratio.
    """
    if not requested_w or not requested_h:
        return None
    w_ratio = actual_w / requested_w
    h_ratio = actual_h / requested_h
    for lo, hi in _KNOWN_DPI_SCALE_BANDS:
        if lo <= w_ratio <= hi and lo <= h_ratio <= hi:
            return round((w_ratio + h_ratio) / 2.0, 4)
    return None


def _build_dpi_corrected_size(requested, ratio):
    """
    Given the originally-requested (x, y, w, h) and a *measured* scale
    ratio (from _detect_dpi_scale_mismatch — never a blind DPI reading),
    compute the corrective target for a second SetWindowPos call.

    Deliberately leaves x, y completely unchanged. Dividing screen
    position by a scale ratio is only valid if the coordinate origin is
    the monitor's own top-left in the same units — on a multi-monitor
    setup the virtual-desktop origin generally isn't (0, 0) for non-
    primary monitors, so a naive x/ratio could move the window to a
    completely different, wrong screen. The reported symptom has only
    ever been about size; this only ever corrects width/height.
    """
    x, y, w, h = requested
    return (x, y, round(w / ratio), round(h / ratio))


def _size_is_plausible(geom) -> bool:
    """
    True if the captured size could plausibly be a real client window.
    The client cannot render below DREAMBOT_MIN_W x DREAMBOT_MIN_H, so
    anything smaller is known-bad data, not a legitimately small window —
    e.g. a geometry read taken mid-minimize/mid-animation. This is checked
    separately from _geometry_is_sane(): a geometry can pass the generic
    sanity check (not wildly out of range) while still being below this
    real, known floor. Only gates whether to trust the *size* — the
    *position* from the same read is restored regardless (the user's
    window was exactly there; we don't second-guess where they put it).
    """
    if not geom or len(geom) != 4:
        return False
    _, _, w, h = geom
    return w >= DREAMBOT_MIN_W and h >= DREAMBOT_MIN_H


def _discover_and_cache(account: str, immediate_pid: int, log_fn=None, cfg: dict = None,
                        restore_geometry: Optional[tuple] = None) -> None:
    """
    Run in a daemon thread after Popen. Polls for the real client PID
    via window title, caches it in launcher_state.json.

    If the window is not found within 120 seconds, keeps watching at low
    frequency (every 30s, up to 30 minutes). The launcher Popen PID is never
    cached as a fallback — see v2.2.0 changelog.

    restore_geometry: optional (x, y, w, h) captured from the previous
    client window before it was closed (relaunch_account only — fresh
    launches via launch_account have nothing to restore from, so they
    never pass this). If the new window is found in time and the geometry
    passes _geometry_is_sane(), best-effort move it back into place.
    Resize is applied too unless the captured size fails
    _size_is_plausible() (below the client's real minimum render size) —
    in that case the position is still restored exactly as captured
    (never clamped or guessed), just without reapplying a size known to
    be bad. Any failure here is logged and swallowed — a missed position
    restore is never worth crashing the launch over.
    """
    def _log(msg):
        if log_fn:
            log_fn(msg)

    result = _discover_with_timeout(account, timeout=120, poll=2)
    if not result:
        # Not confirmed within the initial window — keep watching at low
        # frequency for up to 30 minutes (slow launcher/client boots, proxy
        # delays, jav_config retries routinely exceed a fixed short window;
        # see v2.2.0 changelog). When the window finally appears, the real
        # PID is cached and the position restore below still runs.
        _log(f'⚠️ [{account}] Client window not found within 120s — '
             f'will keep watching for up to 30 minutes.')
        _deadline = time.monotonic() + 1800
        while time.monotonic() < _deadline:
            time.sleep(30)
            try:
                _late = discover_account_process(account)
            except Exception:
                _late = None  # ambiguous or scan failure — keep waiting
            if _late and _late.get('pid'):
                result = _late
                _log(f'✅ [{account}] Client window found late — continuing.')
                break
    if result:
        real_pid = result['pid']
        _set_pid(account, real_pid)
        if result.get('window_id'):
            set_account_window(account, result['window_id'], real_pid)
        write_debug_entry('launcher', {'account': account,
                           'msg': f'Client PID confirmed: {real_pid}'})
        if cfg and cfg.get('debug', False):
            _log(f'✅ [{account}] Client PID confirmed: {real_pid}')

        if restore_geometry is not None:
            new_wid = result.get('window_id')
            if not new_wid:
                _log(f'⚠️ [{account}] New window found but no window_id to restore position to — skipping.')
            elif not _geometry_is_sane(restore_geometry):
                _log(f'⚠️ [{account}] Saved window position looked invalid '
                     f'({restore_geometry}) — skipping restore rather than guessing.')
            else:
                resize_ok = _size_is_plausible(restore_geometry)

                def _dpi_debug_log(msg):
                    # Always written to the persistent debug log regardless
                    # of the debug toggle — this investigation needs a
                    # reliable trail from a real scaled-DPI machine, not
                    # just whatever happened to be visible in the console
                    # at the time.
                    write_debug_entry('launcher_dpi', {'account': account, 'msg': msg})
                    if cfg and cfg.get('debug', False):
                        _log(f'🔍 [{account}] {msg}')

                try:
                    from py.platform_ops import set_window_geometry, get_window_geometry_for_restore
                    x, y, w, h = restore_geometry

                    # Primary path: the original captured rect, exactly as
                    # captured, using the corrected (properly-typed)
                    # SetThreadDpiAwarenessContext fix. No pre-emptive
                    # scaling of any kind — if that fix is doing its job,
                    # SetWindowPos already receives true physical
                    # coordinates and needs nothing further.
                    ok = set_window_geometry(new_wid, x, y, w, h, resize=resize_ok,
                                              debug_log=_dpi_debug_log)

                    # Give the new client window a moment to settle
                    # before re-querying — immediately re-reading right
                    # after SetWindowPos risks catching it mid-transition.
                    if sys.platform == 'win32':
                        time.sleep(0.4)

                    # Verification: re-query using the exact same method
                    # the original capture used. This is the direct,
                    # unambiguous way to see whether what got applied
                    # matches what was requested — no guessing.
                    actual = get_window_geometry_for_restore(new_wid, debug_log=_dpi_debug_log)
                    if actual:
                        ax, ay, aw, ah = actual
                        w_ratio = round(aw / w, 4) if w else None
                        h_ratio = round(ah / h, 4) if h else None
                        _dpi_debug_log(
                            f'Post-restore verification: requested=({x},{y},{w},{h}) '
                            f'actual=({ax},{ay},{aw},{ah}) '
                            f'size_ratio=(w={w_ratio}, h={h_ratio})')

                        # Fallback correction: only fires if the measured
                        # ratio clearly, consistently matches a known
                        # Windows DPI scale preset on both axes — never a
                        # blind pre-emptive scale. Size-only; x/y are
                        # never touched (see _build_dpi_corrected_size's
                        # docstring for why that's deliberate).
                        ratio = (_detect_dpi_scale_mismatch(w, h, aw, ah)
                                 if (resize_ok and sys.platform == 'win32') else None)
                        if ratio is not None:
                            cx, cy, cw, ch = _build_dpi_corrected_size((x, y, w, h), ratio)
                            _dpi_debug_log(
                                f'DPI scale mismatch detected: ratio≈{ratio} matches a known Windows '
                                f'scale preset — applying one corrective SetWindowPos: '
                                f'requested=({x},{y},{w},{h}) corrected=({cx},{cy},{cw},{ch})')
                            ok = set_window_geometry(new_wid, cx, cy, cw, ch, resize=True,
                                                      debug_log=_dpi_debug_log)
                            if sys.platform == 'win32':
                                time.sleep(0.4)
                            final_actual = get_window_geometry_for_restore(new_wid, debug_log=_dpi_debug_log)
                            _dpi_debug_log(
                                f'Post-correction verification: corrected_target=({cx},{cy},{cw},{ch}) '
                                f'final_actual={final_actual}')
                            if final_actual:
                                faw, fah = final_actual[2], final_actual[3]
                                if abs((faw / w if w else 1) - 1.0) > 0.05:
                                    _log(f'⚠️ [{account}] DPI correction did not fully resolve the size '
                                         f'mismatch for "{account}" (requested {w}x{h}, final {faw}x{fah}) '
                                         f'— see debug log for full trail.')
                                elif cfg and cfg.get('debug', False):
                                    _log(f'↩️ [{account}] Detected and corrected a DPI scale mismatch '
                                         f'(ratio≈{ratio}) on restore.')
                        elif resize_ok and w_ratio is not None and abs(w_ratio - 1.0) > 0.10:
                            # Off by more than simple rounding/DWM-inset noise,
                            # but not a clean match to a known scale preset —
                            # logged for visibility, not auto-corrected, since
                            # guessing at an unrecognized ratio risks making
                            # things worse rather than better.
                            _log(f'⚠️ [{account}] Restored size differs from requested '
                                 f'(requested {w}x{h}, actual {aw}x{ah}, ratio {w_ratio}x/{h_ratio}x) '
                                 f'but doesn\'t clearly match a known DPI scale — not auto-correcting. '
                                 f'See debug log.')
                    else:
                        _dpi_debug_log('Post-restore verification: could not re-query window geometry.')

                    if ok:
                        action = 'Restored window position' if resize_ok else \
                                 'Restored window position only — captured size was below the client\'s minimum, not reapplied'
                        write_debug_entry('launcher', {'account': account,
                                           'msg': f'{action} {restore_geometry}'})
                        if cfg and cfg.get('debug', False):
                            _log(f'↩️ [{account}] {action}.')
                        if not resize_ok:
                            _log(f'⚠️ [{account}] Captured size {restore_geometry[2]}x{restore_geometry[3]} '
                                 f'is below the client\'s minimum ({DREAMBOT_MIN_W}x{DREAMBOT_MIN_H}) — '
                                 f'position restored, size left as-is.')
                    else:
                        _log(f'⚠️ [{account}] Could not restore window position — '
                             f'client is open at its default position instead.')
                except Exception as exc:
                    _log(f'⚠️ [{account}] Window position restore failed: {exc} — '
                         f'client is open at its default position instead.')
    else:
        # Do NOT cache the launcher Popen PID as a fallback — it is the
        # launcher JVM, not the client, and it poisons the PID-first
        # screenshot lookup until the next successful discovery (v2.2.0).
        _log(f'⚠️ [{account}] Client window never confirmed after 30 minutes — '
             f'PID not cached; window position restore skipped.')


# ── Public launcher API ────────────────────────────────────────────────────────

def launch_account(cfg: dict, account: str, log_fn=None) -> LaunchResult:
    """
    Fresh launch for 'account'.

    - Fails with action='skipped' if the account appears already running.
      (Preserves the UI and Discord safety behaviour: report it, do not close anything.)
    - Spawns the process and starts background PID discovery.
    - Returns immediately — PID confirmation happens in a daemon thread.

    Use relaunch_account() to explicitly close an existing client first.
    """
    def _log(msg):
        if log_fn:
            log_fn(msg)

    preset = find_preset(cfg, account)
    if not preset:
        return LaunchResult(ok=False, account=account, action='failed',
                            message=f'No launcher preset found for "{account}".')

    launcher, why = validate_launcher_path(cfg)
    if not launcher:
        return LaunchResult(ok=False, account=account, action='failed', message=why)

    # Safety: refuse if already running
    try:
        existing = discover_account_process(account)
    except ValueError as exc:
        return LaunchResult(ok=False, account=account, action='skipped',
                            message=f'Multiple windows matched "{account}" — {exc}. '
                                    f'Close duplicates and retry.')
    if existing:
        return LaunchResult(ok=False, account=account, action='skipped',
                            message=f'"{account}" is already running '
                                    f'(PID {existing.get("pid")}). '
                                    f'Close the existing client before launching again.')

    try:
        immediate_pid = _spawn(cfg, account, preset, launcher, log_fn)
    except Exception as exc:
        return LaunchResult(ok=False, account=account, action='failed',
                            message=f'Launch failed: {exc}')

    _log(f'✅ [{account}] Launcher process started (PID {immediate_pid}). '
         f'Waiting for client window...')

    # Fresh launches have no live capture to restore from — fall back to the
    # persisted last-known-good geometry, if any (see save_account_geometry).
    saved_geometry = get_saved_account_geometry(account)

    threading.Thread(
        target=_discover_and_cache,
        args=(account, immediate_pid, log_fn, cfg),
        kwargs={'restore_geometry': saved_geometry},
        daemon=True,
    ).start()

    return LaunchResult(ok=True, account=account, action='launched',
                        message=f'Launched {account}. Client PID will be confirmed within 120s.',
                        pid=immediate_pid)


def relaunch_account(cfg: dict, account: str, log_fn=None,
                     safe_delay_seconds: int = 10) -> LaunchResult:
    """
    Safely close the existing client for 'account', wait, then relaunch.

    Validation chain (in order):
        1. Window title match → PID  (most trusted: proves ownership)
        2. Saved PID in state file   (only if no window match; refused as ambiguous)

    If no client is found running at all, falls back to a fresh launch.
    Never kills by generic process name.

    Window-position restore: if an existing window is found, its geometry
    (x, y, w, h) is captured via platform_ops.get_window_geometry_for_restore()
    before closing anything — deliberately the GetWindowRect-based capture,
    not the DWM-bounds-based get_window_geometry() that screenshots/clicks
    use, since SetWindowPos (below) operates in GetWindowRect's coordinate
    space, not DWM's. After the relaunch, once the new client window is
    confirmed (same background poll that already discovers/caches its
    PID — see _discover_and_cache), that geometry is best-effort restored
    via platform_ops.set_window_geometry(). Any failure at any step here
    (capture, close, relaunch, re-discovery, or restore) is logged and
    swallowed — losing the window's on-screen position is never worth
    failing the relaunch over.
    """
    def _log(msg):
        if log_fn:
            log_fn(msg)

    def _dbg_log(msg, category='launcher', extra=None):
        """Always write to debug.jsonl; mirror to Monitor only if debug checkbox on."""
        payload = {'account': account, 'msg': msg}
        if extra:
            payload.update(extra)
        write_debug_entry(category, payload)
        if cfg and cfg.get('debug', False):
            _log(msg)

    preset = find_preset(cfg, account)
    if not preset:
        return LaunchResult(ok=False, account=account, action='failed',
                            message=f'No launcher preset found for "{account}".')

    launcher, why = validate_launcher_path(cfg)
    if not launcher:
        return LaunchResult(ok=False, account=account, action='failed', message=why)

    # ── Step 1: discover running client ───────────────────────────────────────
    target_pid = None
    discovery_method = None
    captured_geometry = None  # (x, y, w, h) of the existing window, if found — see docstring

    try:
        window_result = discover_account_process(account)
    except ValueError as exc:
        return LaunchResult(ok=False, account=account, action='skipped',
                            message=f'Multiple windows matched "{account}" — {exc}. '
                                    f'Close duplicates and retry.')

    if window_result:
        pid = window_result.get('pid')
        if not pid:
            # Window is visible but we cannot resolve its PID — do not guess.
            return LaunchResult(
                ok=False, account=account, action='skipped',
                message=(
                    f'Client window found for "{account}", but PID could not be '
                    f'resolved — refusing to relaunch safely. '
                    f'Close the client manually and retry.'
                ),
            )
        target_pid = pid
        discovery_method = 'window'

        # Best-effort geometry capture — never blocks or fails the relaunch.
        # A minimized window, multi-monitor edge case, or any platform_ops
        # failure just means captured_geometry stays None, and the restore
        # step later is skipped with a clear log line — see _discover_and_cache.
        try:
            existing_wid = window_result.get('window_id')
            if existing_wid:
                from py.platform_ops import get_window_geometry_for_restore, is_window_minimized, get_dpi_diagnostics

                def _capture_dpi_log(msg):
                    write_debug_entry('launcher_dpi', {'account': account, 'msg': msg})
                    if cfg and cfg.get('debug', False):
                        _log(f'🔍 [{account}] {msg}')

                if is_window_minimized(existing_wid):
                    _dbg_log(f'ℹ️ [{account}] Existing window is minimized — '
                             f'skipping position capture (nothing meaningful to restore).')
                else:
                    captured_geometry = get_window_geometry_for_restore(existing_wid, debug_log=_capture_dpi_log)
                    if captured_geometry:
                        _dbg_log(f'📐 [{account}] Captured window position {captured_geometry} '
                                 f'before closing.', extra={'geometry': captured_geometry})
                        # Persist to disk too, so a delayed relaunch (break-end,
                        # retry, or after a monitor restart) can still restore it.
                        save_account_geometry(account, captured_geometry)
                        try:
                            _capture_dpi_log(f'Capture-time dpi_diag={get_dpi_diagnostics(existing_wid)}')
                        except Exception:
                            pass
                    else:
                        _dbg_log(f'⚠️ [{account}] Could not read window geometry before closing — '
                                 f'position restore will be skipped after relaunch.')
        except Exception as exc:
            _dbg_log(f'⚠️ [{account}] Geometry capture failed: {exc} — '
                     f'position restore will be skipped after relaunch.')
    elif close_unseen_client(cfg, account, log_fn):
        time.sleep(safe_delay_seconds)
    else:
        # Fallback: saved PID
        from py.platform_ops import is_pid_running
        saved_pid = _get_pid(account)
        if saved_pid and is_pid_running(saved_pid):
            # Ownership unconfirmed — window didn't match. Refuse.
            # Diagnostic: record exactly what the matcher could see, so a
            # false-negative title match is provable from debug.jsonl
            # instead of guessed at after the fact.
            try:
                from py.platform_ops import list_client_window_titles
                _dbg_log(f'🔍 [{account}] Ownership refusal diagnostics — '
                         f'saved PID {saved_pid} alive, no window matched.',
                         extra={'saved_pid': saved_pid,
                                'visible_client_windows':
                                    list_client_window_titles()})
            except Exception:
                pass
            return LaunchResult(ok=False, account=account, action='skipped',
                                message=(
                                    f'A process with saved PID {saved_pid} is running, '
                                    f'but no client window matched "{account}". '
                                    f'Ownership is ambiguous — refusing to close. '
                                    f'Close the client manually and retry.'
                                ))

    # ── Step 2: if nothing running, fresh launch ───────────────────────────────
    if target_pid is None:
        _log(f'⚠️ [{account}] No running client found — launching fresh.')
        try:
            immediate_pid = _spawn(cfg, account, preset, launcher, log_fn)
        except Exception as exc:
            return LaunchResult(ok=False, account=account, action='failed',
                                message=f'Launch failed: {exc}')
        threading.Thread(
            target=_discover_and_cache,
            args=(account, immediate_pid, log_fn, cfg),
            kwargs={'restore_geometry': get_saved_account_geometry(account)},
            daemon=True,
        ).start()
        return LaunchResult(ok=True, account=account, action='launched',
                            message=f'No running client found — launched {account} fresh.',
                            pid=immediate_pid)

    # ── Step 3: safe close ─────────────────────────────────────────────────────
    _dbg_log(f'🔴 [{account}] Closing client (PID {target_pid}, via {discovery_method})...',
             extra={'target_pid': target_pid, 'discovery_method': discovery_method})
    _set_pid(account, None)  # clear stale state before close
    # Mark suppress window BEFORE terminating — watcher detects the script-stop line shortly
    # after this and must not trigger an auto-restart loop.
    set_relaunch_suppress(account, duration_secs=300.0)
    try:
        from py.platform_ops import terminate_process_tree
        terminate_process_tree(target_pid, timeout=10)
    except Exception as exc:
        _log(f'⚠️ [{account}] terminate raised: {exc} — continuing with relaunch.')

    _dbg_log(f'⏳ [{account}] Waiting {safe_delay_seconds}s before relaunch...',
             extra={'safe_delay_seconds': safe_delay_seconds})
    time.sleep(safe_delay_seconds)

    # ── Step 4: relaunch ──────────────────────────────────────────────────────
    try:
        immediate_pid = _spawn(cfg, account, preset, launcher, log_fn,
                               verb='Relaunching', debug_only=True)
    except Exception as exc:
        return LaunchResult(ok=False, account=account, action='failed',
                            message=f'Relaunch failed after closing client: {exc}')

    threading.Thread(
        target=_discover_and_cache,
        args=(account, immediate_pid, log_fn, cfg),
        kwargs={'restore_geometry': captured_geometry},
        daemon=True,
    ).start()

    return LaunchResult(ok=True, account=account, action='relaunched',
                        message=f'Restarted {account} after closing existing client.',
                        pid=immediate_pid)


def smart_launch(cfg: dict, account: str, log_fn=None) -> LaunchResult:
    """
    Smart dispatch: if the account is already running → relaunch_account;
    if not → launch_account.

    Not used by Discord /launch or launch_all (both use launch_account so they
    skip accounts that are already open). Retained for direct caller use where
    relaunch-on-open is explicitly desired.
    """
    try:
        existing = discover_account_process(account)
    except ValueError as exc:
        return LaunchResult(ok=False, account=account, action='skipped',
                            message=f'Multiple windows matched "{account}" — {exc}. '
                                    f'Close duplicates and retry.')

    if existing:
        return relaunch_account(cfg, account, log_fn=log_fn)
    return launch_account(cfg, account, log_fn=log_fn)


def launch_all(cfg: dict, log_fn=None) -> list:
    """
    Launch every account that has a launcher preset, skipping any already running.

    - Staggers launches: 5 seconds between each account.
    - If one account fails or is already open, continues with the rest.
    - Returns list[LaunchResult].

    Uses launch_account (not smart_launch) — accounts that are already open
    are reported as 'skipped', not force-restarted.
    """
    def _log(msg):
        if log_fn:
            log_fn(msg)

    presets = list_presets(cfg)
    if not presets:
        return [LaunchResult(ok=False, account='(all)', action='failed',
                             message='No launcher presets configured.')]

    results = []
    for i, preset in enumerate(presets):
        account = preset.get('account', '').strip()
        if not account:
            continue
        if i > 0:
            _log('⏳ [launch_all] Stagger: waiting 5s before next account...')
            time.sleep(5)
        _log(f'🚀 [launch_all] Processing: {account}')
        results.append(launch_account(cfg, account, log_fn=log_fn))

    return results


