#!/usr/bin/env python3
"""
Telegram Auto-Add Server - STABLE VERSION v3
Each server uses its own unique API credentials

v3 changes (over v2):
  - Warm-up no longer blocks worker startup (worker sleeps internally instead)
  - Explicit invite-error handling with clear logging + account pause
  - Membership verification before inviting (auto-join if not member)
  - /api/debug/workers endpoint
  - /api/diagnose endpoint
  - /api/start-all endpoint (kickstart workers from browser)
  - All v2 features retained
"""

from flask import Flask, send_file, jsonify, request
from flask_cors import CORS
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

# Channel / contact actions
from telethon.tl.functions.channels import (
    InviteToChannelRequest,
    JoinChannelRequest,
)
from telethon.tl.functions.contacts import GetContactsRequest

# Account / session actions
from telethon.tl.functions.account import (
    ResetAuthorizationRequest,
    GetAuthorizationsRequest,
)

import json
import os
import asyncio
import logging
import time
import random
import threading
import requests
from datetime import datetime, timedelta
from collections import defaultdict

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

# ============================================
# CHANGE THIS NUMBER ONLY - 1 TO 5
# ============================================
SERVER_NUMBER = 4  # 1=Dil, 2=sofu, 3=bebby, 4=kaleb, 5=fitsum

SERVERS = {
    1: {'name': 'Dil', 'api_id': 35790598, 'api_hash': 'fa9f62d821f04b03d76d53175e367736', 'url': 'https://dilbedl.onrender.com'},
    2: {'name': 'sofu', 'api_id': 36274756, 'api_hash': 'b70311a2b3547e1ce40e72081dc726dc', 'url': 'https://sofuu.onrender.com'},
    3: {'name': 'bebby', 'api_id': 31590358, 'api_hash': '072edc73e0f4003ddcba1c41d24adb02', 'url': 'https://bebby.onrender.com'},
    4: {'name': 'kaleb', 'api_id': 37539842, 'api_hash': 'a9927e01c5023bf828fe753895d5731b', 'url': 'https://kaleb-bwgb.onrender.com'},
    5: {'name': 'fitsum', 'api_id': 33441396, 'api_hash': 'e6b64536883a7cd95aeb06c73faa1c95', 'url': 'https://fitsum-ev9d.onrender.com'}
}

BOT_TOKEN = '7930542124:AAFg5O4KUu7QFORVkxzowtG0nHAiX0yXXBY'
REPORT_CHAT_ID = '-1002452548749'

# ============================================
# TARGET GROUP
# ============================================
TARGET_GROUP = 'abe_armygrou'

CFG = SERVERS.get(SERVER_NUMBER, SERVERS[1])
SERVER_NAME = CFG['name']
API_ID = CFG['api_id']
API_HASH = CFG['api_hash']
SERVER_URL = CFG['url']
PORT = int(os.environ.get('PORT', 10000))

# ============================================
# GROWTH / PRECISION CONFIG
# ============================================
DAILY_INVITE_CAP_PER_ACCOUNT = int(os.environ.get('DAILY_INVITE_CAP', 40))
NEW_ACCOUNT_WARMUP_HOURS = int(os.environ.get('WARMUP_HOURS', 24))
PEER_FLOOD_PAUSE_HOURS = int(os.environ.get('FLOOD_PAUSE_HOURS', 24))
MAX_INVITES_PER_CYCLE = int(os.environ.get('MAX_PER_CYCLE', 500))
SOURCE_GROUP_LIMIT = int(os.environ.get('SOURCE_LIMIT', 300))

# File paths
ACCOUNTS_FILE = 'accounts.json'
SETTINGS_FILE = 'auto_add_settings.json'
STATS_FILE = 'stats.json'
WORKER_ADDS_FILE = 'worker_adds.json'
SERVER_ADMIN_FILE = 'server_admin.json'
ATTEMPTED_FILE = 'attempted_users.json'
PRIVACY_FAILED_FILE = 'privacy_failed.json'
FLOOD_PAUSE_FILE = 'flood_pause.json'
MIGRATION_FILE = 'migrations.json'

# Storage
accounts = []
temp_sessions = {}
auto_add_settings = {}
running_tasks = {}
worker_adds = defaultdict(list)
server_admin = {}
attempted_users = {}          # uid -> {ts, by, source}
privacy_failed = {}           # uid -> {ts, reason}
flood_pause = {}              # acc_key -> {until, reason}
migrations_done = {}

stats = {
    'total_added': 0, 'today_added': 0, 'verified_total': 0, 'verified_today': 0,
    'last_reset': datetime.now().strftime('%Y-%m-%d'), 'last_verification': None,
    'daily_history': {}, 'worker_stats': {}, 'dead_accounts_removed': 0,
    'started_at': datetime.now().isoformat()
}

OTHER_SERVERS = [
    {'name': 'Dil', 'num': 1, 'url': 'https://dilbedl.onrender.com'},
    {'name': 'sofu', 'num': 2, 'url': 'https://sofuu.onrender.com'},
    {'name': 'bebby', 'num': 3, 'url': 'https://bebby.onrender.com'},
    {'name': 'kaleb', 'num': 4, 'url': 'https://kaleb-bwgb.onrender.com'},
    {'name': 'fitsum', 'num': 5, 'url': 'https://fitsum-ev9d.onrender.com'}
]

file_lock = threading.Lock()

# ============================================
# JSON helpers (atomic write)
# ============================================
def load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path, 'r') as f:
                c = f.read().strip()
                return json.loads(c) if c else default
    except Exception as e:
        logger.error(f"Load error {path}: {e}")
    return default

def save_json(path, data):
    """Atomic write: temp file + rename."""
    with file_lock:
        try:
            tmp = path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2, default=str)
            os.replace(tmp, path)
        except Exception as e:
            logger.error(f"Save error {path}: {e}")

# ============================================
# INITIAL LOAD
# ============================================
accounts = load_json(ACCOUNTS_FILE, [])
auto_add_settings = load_json(SETTINGS_FILE, {})
stats = load_json(STATS_FILE, stats)
worker_adds = defaultdict(list, load_json(WORKER_ADDS_FILE, {}))
server_admin = load_json(SERVER_ADMIN_FILE, {})
attempted_users = load_json(ATTEMPTED_FILE, {})
privacy_failed = load_json(PRIVACY_FAILED_FILE, {})
flood_pause = load_json(FLOOD_PAUSE_FILE, {})
migrations_done = load_json(MIGRATION_FILE, {})

# ============================================
# SIMPLE SYNC WRAPPER
# ============================================
def run_telethon_task(async_func, timeout=60):
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(async_func())
        return result
    except Exception as e:
        logger.error(f"Telethon task error: {e}")
        raise
    finally:
        loop.close()

def get_client(acc):
    return TelegramClient(
        StringSession(acc['session']), API_ID, API_HASH,
        connection_retries=3, retry_delay=1, timeout=30
    )

def reset_daily():
    today = datetime.now().strftime('%Y-%m-%d')
    if stats.get('last_reset') != today:
        stats['today_added'] = 0
        stats['verified_today'] = 0
        stats['last_reset'] = today
        for k in stats.get('worker_stats', {}):
            stats['worker_stats'][k]['today'] = 0
            stats['worker_stats'][k]['verified_today'] = 0
        save_json(STATS_FILE, stats)

def check_account_auth(acc):
    async def _check():
        client = get_client(acc)
        await client.connect()
        try:
            return await client.is_user_authorized()
        finally:
            await client.disconnect()
    try:
        return run_telethon_task(_check, timeout=15)
    except Exception:
        return False

def remove_dead_account(aid, reason=""):
    global accounts
    acc = next((a for a in accounts if a['id'] == aid), None)
    name = acc.get('name', str(aid)) if acc else str(aid)

    accounts = [a for a in accounts if a['id'] != aid]
    auto_add_settings.pop(str(aid), None)
    running_tasks.pop(str(aid), None)
    worker_adds.pop(str(aid), None)
    flood_pause.pop(str(aid), None)

    save_json(ACCOUNTS_FILE, accounts)
    save_json(SETTINGS_FILE, auto_add_settings)
    save_json(WORKER_ADDS_FILE, dict(worker_adds))
    save_json(FLOOD_PAUSE_FILE, flood_pause)

    stats['dead_accounts_removed'] = stats.get('dead_accounts_removed', 0) + 1
    save_json(STATS_FILE, stats)

    logger.warning(f"Removed dead account: {name} | Reason: {reason}")
    try:
        send_telegram(f"<b>{SERVER_NAME}</b>\nRemoved: {name}\nReason: {reason}")
    except Exception:
        pass
    return name

def send_telegram(text):
    try:
        requests.post(
            f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage',
            json={'chat_id': REPORT_CHAT_ID, 'text': text, 'parse_mode': 'HTML'},
            timeout=10
        )
    except Exception as e:
        logger.error(f"Send telegram error: {e}")

# ============================================
# FLOOD / PAUSE HELPERS
# ============================================
def pause_account(acc_key, hours, reason):
    until = (datetime.now() + timedelta(hours=hours)).isoformat()
    flood_pause[acc_key] = {'until': until, 'reason': reason}
    save_json(FLOOD_PAUSE_FILE, flood_pause)
    logger.warning(f"Account {acc_key} paused until {until} ({reason})")

def is_paused(acc_key):
    p = flood_pause.get(acc_key)
    if not p:
        return False
    try:
        until = datetime.fromisoformat(p['until'])
        if datetime.now() < until:
            return True
        flood_pause.pop(acc_key, None)
        save_json(FLOOD_PAUSE_FILE, flood_pause)
        return False
    except Exception:
        return False

def account_daily_count(acc_key):
    ws = stats.get('worker_stats', {}).get(acc_key, {})
    return ws.get('today', 0)

def account_is_warmed_up(acc):
    """New accounts wait NEW_ACCOUNT_WARMUP_HOURS before inviting."""
    if NEW_ACCOUNT_WARMUP_HOURS <= 0:
        return True
    created = acc.get('created_at')
    if not created:
        return True
    try:
        dt = datetime.fromisoformat(created)
        return datetime.now() - dt >= timedelta(hours=NEW_ACCOUNT_WARMUP_HOURS)
    except Exception:
        return True

# ============================================
# TARGET FILTERING
# ============================================
def filter_candidates(candidates, target_member_ids, acc_key):
    cutoff = time.time() - 7 * 24 * 3600
    out = []
    for uid in candidates:
        if uid in target_member_ids:
            continue
        if uid in privacy_failed:
            continue
        att = attempted_users.get(str(uid))
        if att and att.get('ts', 0) > cutoff:
            continue
        out.append(uid)
    return out

def mark_attempted(uid, acc_key, source):
    attempted_users[str(uid)] = {
        'ts': int(time.time()),
        'by': acc_key,
        'source': source or 'unknown'
    }

def mark_privacy_failed(uid, reason):
    privacy_failed[str(uid)] = {'ts': int(time.time()), 'reason': reason}

def prune_old_attempts(max_age_days=7):
    cutoff = time.time() - max_age_days * 24 * 3600
    removed = 0
    for k in list(attempted_users.keys()):
        if attempted_users[k].get('ts', 0) < cutoff:
            del attempted_users[k]
            removed += 1
    if removed:
        save_json(ATTEMPTED_FILE, attempted_users)
    return removed

# ============================================
# AUTO-ADD WORKER
# ============================================
def auto_add_worker(account):
    acc_id = account['id']
    acc_key = str(acc_id)
    joined = False
    cycle_count = 0

    logger.info(f"AUTO-ADD STARTED: {account.get('name')} -> @{TARGET_GROUP}")

    while True:
        try:
            settings = auto_add_settings.get(acc_key, {})
            if not settings.get('enabled', True):
                logger.info(f"[{acc_key}] auto-add disabled in settings; sleeping")
                time.sleep(30)
                continue

            if is_paused(acc_key):
                logger.info(f"[{acc_key}] paused; sleeping")
                time.sleep(60)
                continue

            # Warm-up check lives INSIDE the worker loop (v3 fix)
            if not account_is_warmed_up(account):
                logger.info(f"[{acc_key}] still in warm-up, waiting")
                time.sleep(300)
                continue

            reset_daily()

            # Daily cap check
            if account_daily_count(acc_key) >= DAILY_INVITE_CAP_PER_ACCOUNT:
                logger.info(f"[{acc_key}] hit daily cap ({DAILY_INVITE_CAP_PER_ACCOUNT}), resting")
                time.sleep(600)
                continue

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            client = None
            try:
                client = get_client(account)
                loop.run_until_complete(client.connect())

                if not loop.run_until_complete(client.is_user_authorized()):
                    logger.error(f"[{acc_key}] not authorized")
                    remove_dead_account(acc_id, "Not authorized")
                    break

                me = loop.run_until_complete(client.get_me())
                worker_name = me.first_name or 'User'

                # Pre-populate dialog cache so get_entity works on fresh sessions
                try:
                    loop.run_until_complete(client.get_dialogs(limit=20))
                except Exception:
                    pass

                # Resolve target group
                try:
                    group = loop.run_until_complete(client.get_entity(TARGET_GROUP))
                    logger.info(f"[{acc_key}] resolved @{TARGET_GROUP}: {type(group).__name__}")
                except Exception as e:
                    logger.error(f"[{acc_key}] Cannot resolve target @{TARGET_GROUP}: {type(e).__name__}: {e}")
                    time.sleep(120)
                    continue

                # Verify membership; if not member, try to join
                is_member = False
                try:
                    loop.run_until_complete(client.get_participants(group, limit=1))
                    is_member = True
                    joined = True
                except Exception as e:
                    logger.warning(f"[{acc_key}] Not a member of @{TARGET_GROUP}: {type(e).__name__}: {e}")
                    try:
                        loop.run_until_complete(client(JoinChannelRequest(group)))
                        joined = True
                        is_member = True
                        logger.info(f"[{acc_key}] Joined @{TARGET_GROUP} successfully")
                    except Exception as je:
                        logger.error(f"[{acc_key}] Join failed: {type(je).__name__}: {je}")
                        pause_account(acc_key, 24, f"Cannot join target: {type(je).__name__}")
                        continue

                if not joined and not is_member:
                    logger.warning(f"[{acc_key}] not joined and not member — skipping cycle")
                    time.sleep(120)
                    continue

                # Get current target members (for filtering)
                target_member_ids = set()
                try:
                    participants = loop.run_until_complete(
                        client.get_participants(group, limit=5000)
                    )
                    for p in participants:
                        if p.id:
                            target_member_ids.add(p.id)
                except Exception as e:
                    logger.warning(f"[{acc_key}] Could not list target members: {e}")

                # Collect candidates with source attribution
                source_map = {}

                try:
                    contacts = loop.run_until_complete(client(GetContactsRequest(0)))
                    for c in contacts.users:
                        if c.id and not c.bot:
                            source_map.setdefault(c.id, 'contacts')
                except Exception:
                    pass

                try:
                    dialogs = loop.run_until_complete(client.get_dialogs(limit=500))
                    for d in dialogs:
                        if d.is_user and d.entity and d.entity.id and not getattr(d.entity, 'bot', False):
                            source_map.setdefault(d.entity.id, 'dialogs')
                except Exception:
                    pass

                source_groups = [
                    '@telegram', '@durov', '@TelegramTips', '@contest', '@TelegramNews',
                    '@builders', '@Android', '@iOS', '@Python', '@programming'
                ]
                for sg in source_groups:
                    try:
                        entity = loop.run_until_complete(client.get_entity(sg))
                        participants = loop.run_until_complete(
                            client.get_participants(entity, limit=SOURCE_GROUP_LIMIT)
                        )
                        for user in participants:
                            if user.id and not user.bot:
                                source_map.setdefault(user.id, sg)
                        time.sleep(1)
                    except Exception:
                        pass

                all_ids = list(source_map.keys())
                logger.info(f"[{acc_key}] Candidates: {len(all_ids)} | In target: {len(target_member_ids)}")

                fresh = filter_candidates(all_ids, target_member_ids, acc_key)
                if not fresh:
                    logger.info(f"[{acc_key}] No fresh candidates; resting")
                    time.sleep(300)
                    continue

                random.shuffle(fresh)
                cycle_count += 1
                added_this_cycle = 0
                invite_fail_count = 0
                invite_block_reason = None
                delay = max(25, settings.get('delay_seconds', 25))

                for uid in fresh[:MAX_INVITES_PER_CYCLE]:
                    settings_check = auto_add_settings.get(acc_key, {})
                    if not settings_check.get('enabled', True):
                        break

                    if is_paused(acc_key):
                        logger.info(f"[{acc_key}] paused mid-cycle")
                        break
                    if account_daily_count(acc_key) >= DAILY_INVITE_CAP_PER_ACCOUNT:
                        logger.info(f"[{acc_key}] daily cap reached mid-cycle")
                        break

                    source = source_map.get(uid, 'unknown')

                    try:
                        user_input = loop.run_until_complete(client.get_input_entity(uid))
                        loop.run_until_complete(client(InviteToChannelRequest(group, [user_input])))

                        add_record = {
                            'user_id': uid, 'time': datetime.now().isoformat(),
                            'added_by': worker_name, 'worker_id': acc_id,
                            'source': source
                        }
                        worker_adds[acc_key].append(add_record)
                        mark_attempted(uid, acc_key, source)

                        stats['today_added'] = stats.get('today_added', 0) + 1
                        stats['total_added'] = stats.get('total_added', 0) + 1

                        if acc_key not in stats['worker_stats']:
                            stats['worker_stats'][acc_key] = {
                                'total': 0, 'today': 0,
                                'verified_total': 0, 'verified_today': 0
                            }
                        stats['worker_stats'][acc_key]['today'] += 1
                        stats['worker_stats'][acc_key]['total'] += 1

                        added_this_cycle += 1

                        actual_delay = random.uniform(delay * 0.8, delay * 1.2)
                        time.sleep(actual_delay)

                    except errors.FloodWaitError as e:
                        wait_time = min(e.seconds + random.randint(5, 15), 300)
                        logger.warning(f"[{acc_key}] FloodWait {wait_time}s")
                        time.sleep(wait_time)

                    except errors.PeerFloodError as e:
                        logger.error(f"[{acc_key}] PEER FLOOD: {e}")
                        pause_account(acc_key, PEER_FLOOD_PAUSE_HOURS, "PeerFloodError")
                        break

                    except errors.ChatAdminRequiredError as e:
                        invite_block_reason = f"ChatAdminRequired: {e}"
                        invite_fail_count += 1
                        logger.error(f"[{acc_key}] INVITE BLOCKED: {invite_block_reason}")
                        if invite_fail_count >= 3:
                            pause_account(acc_key, PEER_FLOOD_PAUSE_HOURS, invite_block_reason)
                            break

                    except errors.ChatWriteForbiddenError as e:
                        invite_block_reason = f"ChatWriteForbidden: {e}"
                        invite_fail_count += 1
                        logger.error(f"[{acc_key}] INVITE BLOCKED: {invite_block_reason}")
                        if invite_fail_count >= 3:
                            pause_account(acc_key, PEER_FLOOD_PAUSE_HOURS, invite_block_reason)
                            break

                    except errors.ChannelInvalidError as e:
                        invite_block_reason = f"ChannelInvalid: {e}"
                        invite_fail_count += 1
                        logger.error(f"[{acc_key}] INVITE BLOCKED: {invite_block_reason}")
                        if invite_fail_count >= 3:
                            pause_account(acc_key, PEER_FLOOD_PAUSE_HOURS, invite_block_reason)
                            break

                    except (errors.UserPrivacyRestrictedError,
                            errors.UserNotMutualContactError,
                            errors.UserAlreadyParticipantError,
                            errors.UserKickedError,
                            errors.UserBannedInChannelError) as e:
                        mark_privacy_failed(uid, type(e).__name__)
                        continue

                    except errors.rpcerrorlist.AuthKeyUnregisteredError:
                        logger.error(f"[{acc_key}] Auth key unregistered")
                        remove_dead_account(acc_id, "Auth key unregistered")
                        return

                    except Exception as e:
                        logger.info(f"[{acc_key}] Invite failed for {uid}: {type(e).__name__}: {e}")
                        continue

                    if added_this_cycle % 10 == 0:
                        save_json(STATS_FILE, stats)
                        save_json(WORKER_ADDS_FILE, dict(worker_adds))
                        save_json(ATTEMPTED_FILE, attempted_users)
                        save_json(PRIVACY_FAILED_FILE, privacy_failed)

                logger.info(
                    f"[{acc_key}] Cycle {cycle_count}: +{added_this_cycle} | "
                    f"Today: {stats['today_added']} | Total: {stats['total_added']}"
                )
                save_json(STATS_FILE, stats)
                save_json(WORKER_ADDS_FILE, dict(worker_adds))
                save_json(ATTEMPTED_FILE, attempted_users)
                save_json(PRIVACY_FAILED_FILE, privacy_failed)

            except errors.rpcerrorlist.AuthKeyUnregisteredError:
                logger.error(f"[{acc_key}] Auth key unregistered")
                remove_dead_account(acc_id, "Auth key unregistered")
                break
            except Exception as e:
                logger.error(f"[{acc_key}] Loop error: {type(e).__name__}: {e}")
            finally:
                if client is not None:
                    try:
                        loop.run_until_complete(client.disconnect())
                    except Exception:
                        pass
                try:
                    loop.close()
                except Exception:
                    pass

            rest = random.randint(60, 180)
            time.sleep(rest)

        except Exception as e:
            logger.error(f"[{acc_key}] Critical worker error: {type(e).__name__}: {e}")
            time.sleep(60)

def start_auto_add(account):
    acc_key = str(account['id'])
    if acc_key in running_tasks and running_tasks[acc_key].is_alive():
        logger.info(f"Worker already running for {acc_key}")
        return
    t = threading.Thread(target=auto_add_worker, args=(account,), daemon=True, name=f"worker-{acc_key}")
    t.start()
    running_tasks[acc_key] = t
    logger.info(f"Started worker for: {account.get('name', account['id'])} (key={acc_key})")

def resume_all_workers():
    count = 0
    for acc in accounts:
        acc_key = str(acc['id'])
        if auto_add_settings.get(acc_key, {}).get('enabled', True):
            start_auto_add(acc)
            count += 1
        else:
            logger.info(f"[{acc_key}] worker not started (auto-add disabled)")
    logger.info(f"Resumed {count} workers on boot (of {len(accounts)} accounts)")

# ============================================
# MIGRATION
# ============================================
def run_migrations():
    if migrations_done.get('target_group_v2'):
        return
    changed = 0
    for k, v in auto_add_settings.items():
        if v.get('target_group') == 'Abe_armygroup':
            v['target_group'] = TARGET_GROUP
            changed += 1
    if changed:
        save_json(SETTINGS_FILE, auto_add_settings)
        logger.info(f"Migrated {changed} account(s) -> {TARGET_GROUP}")
    migrations_done['target_group_v2'] = True
    save_json(MIGRATION_FILE, migrations_done)

# ============================================
# FLASK ROUTES
# ============================================
@app.route('/')
@app.route('/auto-add')
def auto_add_page():
    return send_file('auto_add.html')

@app.route('/login')
def login_page():
    return send_file('login.html')

@app.route('/dashboard')
def dashboard_page():
    return send_file('dashboard.html')

@app.route('/dash')
def dash_page():
    return send_file('dash.html')

@app.route('/all')
def all_page():
    return send_file('all.html')

@app.route('/ping')
def ping():
    return jsonify({
        'status': 'ok',
        'server': SERVER_NAME,
        'api_id': API_ID,
        'target_group': TARGET_GROUP,
        'workers': sum(1 for t in running_tasks.values() if t.is_alive()),
        'accounts': len(accounts)
    })

@app.route('/api/server-info')
def server_info():
    return jsonify({
        'success': True,
        'server': {
            'number': SERVER_NUMBER,
            'name': SERVER_NAME,
            'url': SERVER_URL,
            'target_group': TARGET_GROUP,
            'api_id': API_ID,
            'daily_cap': DAILY_INVITE_CAP_PER_ACCOUNT,
            'warmup_hours': NEW_ACCOUNT_WARMUP_HOURS,
            'flood_pause_hours': PEER_FLOOD_PAUSE_HOURS
        }
    })

@app.route('/api/accounts')
def get_accounts():
    acc_list = []
    for a in accounts:
        aid_str = str(a['id'])
        ws = stats.get('worker_stats', {}).get(aid_str, {})
        is_admin = server_admin.get(str(SERVER_NUMBER)) == a['id']
        worker = running_tasks.get(aid_str)
        acc_list.append({
            'id': a['id'],
            'name': a.get('name', '?'),
            'phone': a.get('phone', ''),
            'username': a.get('username', ''),
            'active': a.get('active', True),
            'auto_add_enabled': auto_add_settings.get(aid_str, {}).get('enabled', True),
            'is_admin': is_admin,
            'paused': is_paused(aid_str),
            'warmed_up': account_is_warmed_up(a),
            'worker_alive': bool(worker and worker.is_alive()),
            'stats': {
                'total_attempted': ws.get('total', 0),
                'today_attempted': ws.get('today', 0),
                'total_verified': ws.get('verified_total', 0),
                'today_verified': ws.get('verified_today', 0)
            }
        })
    return jsonify({'success': True, 'accounts': acc_list, 'target_group': TARGET_GROUP})

@app.route('/api/add-account', methods=['POST'])
def add_account():
    try:
        data = request.json
        phone = data.get('phone', '').strip()
        if not phone:
            return jsonify({'success': False, 'error': 'Phone number required'})
        if not phone.startswith('+'):
            phone = '+' + phone

        logger.info(f"Sending code to {phone} using API_ID: {API_ID}")

        async def send_code():
            client = TelegramClient(StringSession(), API_ID, API_HASH)
            await client.connect()
            try:
                result = await client.send_code_request(phone)
                sid = str(int(time.time() * 1000))
                temp_sessions[sid] = {
                    'phone': phone,
                    'hash': result.phone_code_hash,
                    'session': client.session.save()
                }
                logger.info(f"Code sent to {phone}, session: {sid}")
                return {'success': True, 'session_id': sid}
            except errors.FloodWaitError as e:
                return {'success': False, 'error': f'Too many attempts. Wait {e.seconds}s'}
            except errors.PhoneNumberInvalidError:
                return {'success': False, 'error': 'Invalid phone number'}
            except Exception as e:
                logger.error(f"Send code error: {e}")
                return {'success': False, 'error': str(e)}
            finally:
                await client.disconnect()

        result = run_telethon_task(send_code, timeout=45)
        return jsonify(result)
    except Exception as e:
        logger.error(f"Add account error: {e}")
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/verify-code', methods=['POST'])
def verify_code():
    try:
        data = request.json
        code = data.get('code', '').strip()
        sid = data.get('session_id', '')
        pwd = data.get('password', '')

        if not sid or sid not in temp_sessions:
            return jsonify({'success': False, 'error': 'Session expired. Request new code.'})

        td = temp_sessions[sid]

        async def verify():
            client = TelegramClient(StringSession(td['session']), API_ID, API_HASH)
            await client.connect()
            try:
                try:
                    await client.sign_in(td['phone'], code, phone_code_hash=td['hash'])
                except errors.SessionPasswordNeededError:
                    if not pwd:
                        return {'need_password': True}
                    await client.sign_in(password=pwd)

                me = await client.get_me()
                new_id = int(time.time() * 1000)

                new_acc = {
                    'id': new_id,
                    'phone': me.phone or td['phone'],
                    'name': (me.first_name or '') + (' ' + me.last_name if me.last_name else 'User'),
                    'username': me.username or '',
                    'session': client.session.save(),
                    'active': True,
                    'created_at': datetime.now().isoformat()
                }
                accounts.append(new_acc)
                save_json(ACCOUNTS_FILE, accounts)

                auto_add_settings[str(new_id)] = {
                    'enabled': True,
                    'target_group': TARGET_GROUP,
                    'delay_seconds': 25,
                    'auto_join': True
                }
                save_json(SETTINGS_FILE, auto_add_settings)

                if 'worker_stats' not in stats:
                    stats['worker_stats'] = {}
                stats['worker_stats'][str(new_id)] = {
                    'total': 0, 'today': 0, 'verified_total': 0, 'verified_today': 0
                }
                save_json(STATS_FILE, stats)

                # v3: ALWAYS start worker; warm-up lives inside the worker loop
                start_auto_add(new_acc)
                started = True
                is_warm = not account_is_warmed_up(new_acc)
                logger.info(f"Worker started for new account {new_id} (warm-up active: {is_warm})")

                return {
                    'success': True,
                    'account': {'id': new_id, 'name': new_acc['name'], 'phone': new_acc['phone']},
                    'auto_add_started': started,
                    'warmup_hours': NEW_ACCOUNT_WARMUP_HOURS,
                    'warmup_active': is_warm
                }
            except errors.PhoneCodeInvalidError:
                return {'success': False, 'error': 'Invalid code'}
            except errors.PhoneCodeExpiredError:
                return {'success': False, 'error': 'Code expired'}
            except errors.PasswordHashInvalidError:
                return {'success': False, 'error': 'Wrong 2FA password'}
            except Exception as e:
                logger.error(f"Verify error: {e}")
                return {'success': False, 'error': str(e)}
            finally:
                await client.disconnect()

        result = run_telethon_task(verify, timeout=60)
        return jsonify(result)
    except Exception as e:
        logger.error(f"Verify route error: {e}")
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/remove-account', methods=['POST'])
def remove_account():
    data = request.json
    aid = data.get('accountId')
    if not aid:
        return jsonify({'success': False, 'error': 'accountId required'})
    remove_dead_account(aid, "Removed by user")
    return jsonify({'success': True})

@app.route('/api/auto-add-settings', methods=['GET', 'POST'])
def auto_add_settings_route():
    if request.method == 'GET':
        aid = request.args.get('accountId')
        if not aid:
            return jsonify({'success': False, 'error': 'accountId required'})
        s = auto_add_settings.get(str(aid), {})
        ws = stats.get('worker_stats', {}).get(str(aid), {})
        return jsonify({
            'success': True,
            'settings': {
                'enabled': s.get('enabled', True),
                'target_group': s.get('target_group', TARGET_GROUP),
                'delay_seconds': s.get('delay_seconds', 25),
                'auto_join': s.get('auto_join', True),
                'added_today': ws.get('today', 0),
                'total_added': ws.get('total', 0),
                'daily_cap': DAILY_INVITE_CAP_PER_ACCOUNT,
                'paused': is_paused(str(aid))
            }
        })
    else:
        data = request.json
        aid = data.get('accountId')
        if not aid:
            return jsonify({'success': False, 'error': 'accountId required'})
        acc_key = str(aid)
        auto_add_settings[acc_key] = {
            'enabled': bool(data.get('enabled', True)),
            'target_group': (data.get('target_group') or TARGET_GROUP).lstrip('@'),
            'delay_seconds': int(data.get('delay_seconds', 25)),
            'auto_join': bool(data.get('auto_join', True))
        }
        save_json(SETTINGS_FILE, auto_add_settings)

        if auto_add_settings[acc_key]['enabled']:
            acc = next((a for a in accounts if a['id'] == aid), None)
            if acc:
                start_auto_add(acc)
        return jsonify({'success': True, 'settings': auto_add_settings[acc_key]})

@app.route('/api/auto-add-stats')
def auto_add_stats():
    aid = request.args.get('accountId')
    ws = stats.get('worker_stats', {}).get(str(aid), {})
    worker = running_tasks.get(str(aid))
    return jsonify({
        'success': True,
        'added_today': ws.get('today', 0),
        'total_added': ws.get('total', 0),
        'daily_cap': DAILY_INVITE_CAP_PER_ACCOUNT,
        'paused': is_paused(str(aid)),
        'worker_alive': bool(worker and worker.is_alive())
    })

@app.route('/api/test-auto-add', methods=['POST'])
def test_auto_add():
    data = request.json
    aid = data.get('accountId')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _test():
        client = get_client(acc)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                return {'success': False, 'error': 'Not authorized'}
            try:
                await client.get_dialogs(limit=10)
            except Exception:
                pass
            group = await client.get_entity(TARGET_GROUP)
            is_member = True
            member_error = None
            try:
                await client.get_participants(group, limit=1)
            except Exception as e:
                is_member = False
                member_error = f"{type(e).__name__}: {e}"
            participants = await client.get_participants(group, limit=5000)
            member_ids = {p.id for p in participants if p.id}
            return {
                'success': True,
                'target_group': TARGET_GROUP,
                'group_members': len(member_ids),
                'available_members': max(0, len(member_ids) - len(attempted_users)),
                'is_member': is_member,
                'member_error': member_error
            }
        finally:
            await client.disconnect()

    try:
        res = run_telethon_task(_test, timeout=30)
        return jsonify(res)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/group-stats')
def group_stats():
    acc_id = request.args.get('accountId')
    acc = next((a for a in accounts if str(a['id']) == str(acc_id)), accounts[0] if accounts else None)
    if not acc:
        return jsonify({'success': False, 'error': 'No account available'})

    async def _stats():
        client = get_client(acc)
        await client.connect()
        try:
            try:
                await client.get_dialogs(limit=10)
            except Exception:
                pass
            group = await client.get_entity(TARGET_GROUP)
            participants = await client.get_participants(group, limit=5000)
            return len(participants)
        finally:
            await client.disconnect()

    try:
        size = run_telethon_task(_stats, timeout=30)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

    by_source = defaultdict(int)
    for acc_key, recs in worker_adds.items():
        for r in recs:
            by_source[r.get('source', 'unknown')] += 1

    return jsonify({
        'success': True,
        'target_group': TARGET_GROUP,
        'group_size': size,
        'attempted_total': len(attempted_users),
        'privacy_failed_total': len(privacy_failed),
        'by_source': dict(by_source)
    })

@app.route('/api/attempted-stats')
def attempted_stats():
    by_source = defaultdict(int)
    for uid, meta in attempted_users.items():
        by_source[meta.get('source', 'unknown')] += 1
    return jsonify({
        'success': True,
        'attempted_total': len(attempted_users),
        'privacy_failed_total': len(privacy_failed),
        'by_source': dict(by_source)
    })

@app.route('/api/send-report')
def send_report():
    reset_daily()
    lines = [
        f"<b>{SERVER_NAME}</b> — Auto-Add Report",
        f"Target: @{TARGET_GROUP}",
        f"Accounts: {len(accounts)}",
        f"Today added: {stats.get('today_added', 0)}",
        f"Total added: {stats.get('total_added', 0)}",
        f"Attempted pool: {len(attempted_users)}",
        f"Privacy-blocked: {len(privacy_failed)}",
        f"Paused accounts: {len(flood_pause)}"
    ]
    send_telegram("\n".join(lines))
    return jsonify({'success': True})

@app.route('/api/terminate-session', methods=['POST'])
def terminate_session():
    data = request.json
    aid = data.get('accountId')
    session_hash = data.get('hash')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _term():
        client = get_client(acc)
        await client.connect()
        try:
            await client(ResetAuthorizationRequest(hash=int(session_hash)))
            return True
        finally:
            await client.disconnect()

    try:
        run_telethon_task(_term, timeout=30)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/terminate-sessions', methods=['POST'])
def terminate_sessions():
    data = request.json
    aid = data.get('accountId')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _term():
        client = get_client(acc)
        await client.connect()
        try:
            await client(ResetAuthorizationRequest(hash=0))
            return True
        finally:
            await client.disconnect()

    try:
        run_telethon_task(_term, timeout=30)
        return jsonify({'success': True, 'message': 'All other sessions terminated'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/get-sessions', methods=['POST'])
def get_sessions():
    data = request.json
    aid = data.get('accountId')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _sess():
        client = get_client(acc)
        await client.connect()
        try:
            res = await client(GetAuthorizationsRequest())
            return res
        finally:
            await client.disconnect()

    try:
        res = run_telethon_task(_sess, timeout=30)
        sessions = []
        for a in res.authorizations:
            sessions.append({
                'hash': a.hash,
                'device_model': a.device_model,
                'platform': a.platform,
                'ip': a.ip,
                'country': a.country,
                'date_active': int(a.date_active.timestamp()) if a.date_active else 0,
                'current': a.current
            })
        current_hash = next((s['hash'] for s in sessions if s['current']), None)
        return jsonify({'success': True, 'sessions': sessions, 'current_hash': current_hash})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/get-messages', methods=['POST'])
def get_messages():
    data = request.json
    aid = data.get('accountId')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _msgs():
        client = get_client(acc)
        await client.connect()
        try:
            dialogs = await client.get_dialogs(limit=100)
            chats = []
            messages = []
            for d in dialogs:
                chat_type = 'user'
                if d.is_group:
                    chat_type = 'group'
                elif d.is_channel:
                    chat_type = 'channel'
                elif d.entity and getattr(d.entity, 'bot', False):
                    chat_type = 'bot'
                chats.append({
                    'id': str(d.id),
                    'title': d.name or 'Unknown',
                    'type': chat_type,
                    'lastMessage': d.message.message if d.message else '',
                    'lastMessageDate': int(d.message.date.timestamp()) if d.message and d.message.date else 0,
                    'unread': d.unread_count or 0
                })
                if d.message:
                    messages.append({
                        'chatId': str(d.id),
                        'text': d.message.message or '',
                        'date': int(d.message.date.timestamp()) if d.message.date else 0,
                        'out': bool(d.message.out),
                        'id': d.message.id
                    })
            return {'success': True, 'chats': chats, 'messages': messages}
        finally:
            await client.disconnect()

    try:
        return jsonify(run_telethon_task(_msgs, timeout=45))
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/api/send-message', methods=['POST'])
def send_message():
    data = request.json
    aid = data.get('accountId')
    chat_id = data.get('chatId')
    message = data.get('message', '')
    acc = next((a for a in accounts if a['id'] == aid), None)
    if not acc:
        return jsonify({'success': False, 'error': 'Account not found'})

    async def _send():
        client = get_client(acc)
        await client.connect()
        try:
            await client.send_message(int(chat_id), message)
            return True
        finally:
            await client.disconnect()

    try:
        run_telethon_task(_send, timeout=30)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

# ============================================
# DEBUG / DIAGNOSE / KICKSTART
# ============================================
@app.route('/api/debug/workers')
def debug_workers():
    return jsonify({
        'server': SERVER_NAME,
        'accounts': len(accounts),
        'running_workers': [
            {'account_id': k, 'alive': t.is_alive(), 'name': t.name}
            for k, t in running_tasks.items()
        ],
        'enabled_settings': {k: v.get('enabled', True) for k, v in auto_add_settings.items()},
        'paused': flood_pause,
        'warmup_hours': NEW_ACCOUNT_WARMUP_HOURS,
        'warmed_up': {str(a['id']): account_is_warmed_up(a) for a in accounts},
        'stats_today': stats.get('today_added', 0),
        'stats_total': stats.get('total_added', 0),
        'attempted_pool': len(attempted_users),
        'privacy_failed': len(privacy_failed),
        'target_group': TARGET_GROUP
    })

@app.route('/api/start-all', methods=['POST'])
def start_all_workers():
    """Kickstart workers for all enabled accounts."""
    started = 0
    skipped = 0
    for acc in accounts:
        acc_key = str(acc['id'])
        if is_paused(acc_key):
            skipped += 1
            continue
        if not auto_add_settings.get(acc_key, {}).get('enabled', True):
            skipped += 1
            continue
        start_auto_add(acc)
        started += 1
    return jsonify({'success': True, 'started': started, 'skipped': skipped})

@app.route('/api/clear-pause', methods=['POST'])
def clear_pause():
    """Clear pause for one account or all."""
    data = request.json or {}
    aid = data.get('accountId')
    if aid:
        flood_pause.pop(str(aid), None)
        save_json(FLOOD_PAUSE_FILE, flood_pause)
        return jsonify({'success': True, 'cleared': str(aid)})
    count = len(flood_pause)
    flood_pause.clear()
    save_json(FLOOD_PAUSE_FILE, flood_pause)
    return jsonify({'success': True, 'cleared_all': count})

@app.route('/api/diagnose')
def diagnose():
    """End-to-end diagnostic. No auth — remove before production if concerned."""
    result = {
        'server': SERVER_NAME,
        'target_group': TARGET_GROUP,
        'accounts_loaded': len(accounts),
        'enabled_accounts': sum(
            1 for a in accounts
            if auto_add_settings.get(str(a['id']), {}).get('enabled', True)
        ),
        'running_workers': sum(1 for t in running_tasks.values() if t.is_alive()),
        'paused_accounts': len(flood_pause),
        'attempted_pool': len(attempted_users),
        'privacy_failed': len(privacy_failed),
        'warmup_hours': NEW_ACCOUNT_WARMUP_HOURS,
        'checks': []
    }

    if not accounts:
        result['checks'].append({
            'name': 'accounts',
            'ok': False,
            'detail': 'No accounts loaded. Free tier wipes accounts.json on restart — re-add via /login or upgrade to a paid plan with persistent disk.'
        })
        return jsonify(result)

    acc = accounts[0]
    result['checks'].append({
        'name': 'accounts',
        'ok': True,
        'detail': f'{len(accounts)} account(s), first: {acc.get("name")}'
    })

    # Account authorization
    try:
        auth = check_account_auth(acc)
        result['checks'].append({
            'name': 'account_auth',
            'ok': auth,
            'detail': 'Session valid' if auth else 'Session stale — re-login via /login'
        })
    except Exception as e:
        result['checks'].append({
            'name': 'account_auth',
            'ok': False,
            'detail': str(e)
        })

    # Target group
    async def _check_group():
        client = get_client(acc)
        await client.connect()
        try:
            try:
                await client.get_dialogs(limit=20)
            except Exception:
                pass
            entity = await client.get_entity(TARGET_GROUP)

            is_member = False
            try:
                await client.get_participants(entity, limit=1)
                is_member = True
            except Exception:
                pass

            joined_now = False
            join_error = None
            if not is_member:
                try:
                    await client(JoinChannelRequest(entity))
                    joined_now = True
                    is_member = True
                except Exception as e:
                    join_error = f"{type(e).__name__}: {e}"

            member_count = 0
            member_error = None
            try:
                participants = await client.get_participants(entity, limit=10000)
                member_count = len(participants)
            except Exception as e:
                member_error = f"{type(e).__name__}: {e}"

            return {
                'entity_type': type(entity).__name__,
                'entity_title': getattr(entity, 'title', None),
                'is_member': is_member,
                'joined_now': joined_now,
                'join_error': join_error,
                'member_count': member_count,
                'member_error': member_error,
                'is_broadcast': getattr(entity, 'broadcast', None),
                'is_megagroup': getattr(entity, 'megagroup', None),
                'join_request_enabled': getattr(entity, 'join_request', None),
                'admin_rights_present': getattr(entity, 'admin_rights', None) is not None
            }
        finally:
            await client.disconnect()

    try:
        group_result = run_telethon_task(_check_group, timeout=45)
        result['checks'].append({
            'name': 'target_group',
            'ok': group_result['is_member'] and group_result['member_count'] > 0,
            'detail': group_result
        })
    except Exception as e:
        result['checks'].append({
            'name': 'target_group',
            'ok': False,
            'detail': f'Could not resolve @{TARGET_GROUP}: {type(e).__name__}: {e}'
        })

    return jsonify(result)

# ============================================
# BOOT
# ============================================
def boot():
    run_migrations()
    prune_old_attempts()
    resume_all_workers()

try:
    boot()
except Exception as e:
    logger.error(f"Boot error: {e}")

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT)
