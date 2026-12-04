from flask import Flask, jsonify, request, render_template_string, Response, send_file
from flask_sock import Sock
import subprocess
import json
import os
import re
import socket
import struct
import threading
import time
import queue
import uuid
from datetime import datetime
import logging
logging.basicConfig(level=logging.DEBUG,
                    format='%(asctime)s %(name)s %(levelname)s %(message)s')
logging.getLogger('werkzeug').setLevel(logging.WARNING)  # silence Flask request noise

from iax2 import IAX2Client

app  = Flask(__name__)
sock = Sock(app)

@app.after_request
def add_cache_headers(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma']        = 'no-cache'
    response.headers['Expires']       = '0'
    return response

try:
    from config import AUDIO_WS_URL
except ImportError:
    AUDIO_WS_URL = ''

try:
    from config import ALLSTAR_HOST
except ImportError:
    ALLSTAR_HOST = '127.0.0.1'
try:
    from config import ALLSTAR_PORT
except ImportError:
    ALLSTAR_PORT = 4569
try:
    from config import ALLSTAR_USER
except ImportError:
    ALLSTAR_USER = 'iaxrpt'
try:
    from config import ALLSTAR_SECRET
except ImportError:
    ALLSTAR_SECRET = ''
try:
    from config import ALLSTAR_NODE
except ImportError:
    ALLSTAR_NODE = ''
try:
    from config import ALLSTAR_LOCAL_PORT
except ImportError:
    ALLSTAR_LOCAL_PORT = 0
try:
    from config import ALLSTAR_CONTEXT
except ImportError:
    ALLSTAR_CONTEXT = 'radio-iaxrpt'
try:
    from config import ALLSTAR_AMI_USER
except ImportError:
    ALLSTAR_AMI_USER = 'dispatcher'
try:
    from config import ALLSTAR_AMI_SECRET
except ImportError:
    ALLSTAR_AMI_SECRET = ''
try:
    from config import ALLSTAR_AMI_PORT
except ImportError:
    ALLSTAR_AMI_PORT = 5038
try:
    from config import ALLSTAR_DTMF_PTT
except ImportError:
    ALLSTAR_DTMF_PTT = False

try:
    from config import API_KEY
except ImportError:
    API_KEY = ''

try:
    from config import LISTEN_PORT
except ImportError:
    LISTEN_PORT = 9090

try:
    from config import DVSWITCH_SCRIPT
except ImportError:
    DVSWITCH_SCRIPT = '/opt/MMDVM_Bridge/dvswitch.sh'
try:
    from config import CONNECT_TGIF_SCRIPT
except ImportError:
    CONNECT_TGIF_SCRIPT = '/opt/MMDVM_Bridge/connectTGIF.sh'
try:
    from config import CONNECT_BM_SCRIPT
except ImportError:
    CONNECT_BM_SCRIPT = '/opt/MMDVM_Bridge/connectBM.sh'
try:
    from config import STFU_SERVICE
except ImportError:
    STFU_SERVICE = 'stfu.service'
try:
    from config import ANALOG_BRIDGE_SERVICE
except ImportError:
    ANALOG_BRIDGE_SERVICE = 'analog_bridge.service'
try:
    from config import MMDVM_SERVICE
except ImportError:
    MMDVM_SERVICE = 'mmdvm_bridge.service'
try:
    from config import DVSWITCHPLAYER_PORT
except ImportError:
    DVSWITCHPLAYER_PORT = 8080

try:
    from config import TR_API_KEY
except ImportError:
    TR_API_KEY = ''
try:
    from config import TR_AUDIO_DIR
except ImportError:
    TR_AUDIO_DIR = '/tmp/dispatcher-tr-audio'
try:
    from config import TR_MAX_CALLS
except ImportError:
    TR_MAX_CALLS = 5000
try:
    from config import TR_SYSTEMS
except ImportError:
    # Map short_name → display label. Auto-populated from uploads if not set.
    TR_SYSTEMS = {}
try:
    from config import SDR_SCANNER_URL
except ImportError:
    SDR_SCANNER_URL = 'http://172.31.10.192:8080'
try:
    from config import YSF_DECODER_URL
except ImportError:
    YSF_DECODER_URL = 'http://127.0.0.1:8082'
try:
    from config import YSF_GATEWAY_INI
except ImportError:
    YSF_GATEWAY_INI = '/opt/MMDVM_Bridge/YSFClients/YSFGateway/YSFGateway.ini'
try:
    from config import YSF_HOSTS_FILE
except ImportError:
    YSF_HOSTS_FILE = '/opt/MMDVM_Bridge/YSFClients/YSFGateway/YSFHosts.txt'
try:
    from config import YSF_HOSTS_TOKEN
except ImportError:
    YSF_HOSTS_TOKEN = ''
try:
    from config import YSF_GATEWAY_SERVICE
except ImportError:
    YSF_GATEWAY_SERVICE = 'ysf_gateway.service'


FAVORITES_FILE     = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'favorites.json')
AS_FAVORITES_FILE  = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'as_favorites.json')
LAST_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'last_state.json')
TG_NAMES_CACHE  = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tg_names_cache.json')

# Trunk Recorder audio storage
os.makedirs(TR_AUDIO_DIR, exist_ok=True)
TR_CALLS_FILE = os.path.join(TR_AUDIO_DIR, 'calls.json')

# Call history (newest first). Persisted to TR_CALLS_FILE across restarts.
tr_calls_lock = threading.Lock()

def _load_tr_calls():
    """Load call history from disk, dropping entries whose audio file is gone."""
    try:
        with open(TR_CALLS_FILE) as f:
            calls = json.load(f)
        existing = set(os.listdir(TR_AUDIO_DIR))
        valid = [c for c in calls if c.get('audio') and c['audio'] in existing]
        return sorted(valid, key=lambda c: c.get('start_time', 0), reverse=True)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []

def _save_tr_calls():
    """Persist current call list to disk (called under tr_calls_lock)."""
    try:
        with open(TR_CALLS_FILE, 'w') as f:
            json.dump(tr_calls, f)
    except OSError:
        pass

tr_calls = _load_tr_calls()

# Known systems: short_name → display label (seeded from config, grows on upload)
tr_systems = dict(TR_SYSTEMS)

# Talkgroups seen from live calls: short_name → {tg_id(int) → {tag, label, group, description}}
tr_seen_tgs = {}

# Rebuild tr_systems and tr_seen_tgs from persisted call history so they
# survive restarts without waiting for the next live upload.
for _c in tr_calls:
    _sn = _c.get('system', '')
    if _sn and _sn not in tr_systems:
        tr_systems[_sn] = _c.get('system_label') or _sn
    if _sn and _c.get('talkgroup') is not None:
        tr_seen_tgs.setdefault(_sn, {}).setdefault(int(_c['talkgroup']), {
            'tag':         _c.get('talkgroup_tag', ''),
            'label':       _c.get('talkgroup_label', ''),
            'group':       _c.get('talkgroup_group', ''),
            'description': _c.get('talkgroup_description', ''),
        })

# Talkgroup lookup: short_name → {talkgroup_id(int) → {tag, description, group}}
tr_talkgroups      = {}
tr_talkgroups_lock = threading.Lock()
TR_TG_DIR          = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tr_talkgroups')
os.makedirs(TR_TG_DIR, exist_ok=True)

def _tg_file(short_name):
    return os.path.join(TR_TG_DIR, short_name.replace('/', '_') + '.json')

def _load_all_tg_files():
    for fname in os.listdir(TR_TG_DIR):
        if not fname.endswith('.json'):
            continue
        short_name = fname[:-5]
        try:
            with open(os.path.join(TR_TG_DIR, fname)) as f:
                data = json.load(f)
            # keys stored as strings in JSON; convert to int on load
            tr_talkgroups[short_name] = {int(k): v for k, v in data.items()}
        except Exception as e:
            print(f'Warning: could not load TG file {fname}: {e}')

_load_all_tg_files()

ABINFO_ACTIVE  = '/tmp/ABInfo_31001.json'
AB_LOG         = '/var/log/dvswitch/Analog_Bridge.log'
TGLIST_BM      = '/tmp/TGList_BM.txt'
TGLIST_TGIF    = '/tmp/TGList_TGIF.txt'
TGIF_NODE_LIST = '/tmp/TGIF_node_list.txt'
DMRIDS_FILE    = '/var/lib/mmdvm/DMRIds.dat'
USRP_HOST      = '127.0.0.1'
USRP_PORT      = 31001
USRP_LISTEN    = 31002

LOG_FILES = {
    'mmdvm':    '/var/log/mmdvm/MMDVM_Bridge-{date}.log',
    'analog':   '/var/log/dvswitch/Analog_Bridge-{date}.log',
    'stfu':     '/var/log/dvswitch/STFU.log',
    'watchdog': '/var/log/dispatcher-watchdog.log',
}

# -------------------------
# ACTIVE TX STATE
# -------------------------
active_tx = {
    "active":   False,
    "callsign": "",
    "dmr_id":   "",
    "tg":       "",
    "tg_name":  "",
    "started":  "",
}
clear_tx_gen = [0]  # mutable counter; increment to cancel pending clear_tx threads

usrp_state = {
    "connected":       False,
    "registered":      False,
    "last_packet":     0,
    "last_reg_sent":   0,
    "last_connected":  0,   # last time a USRP packet was actually received
}

ysf_relay_state = {"connected": False}

sse_clients = []
sse_lock    = threading.Lock()

def push_event(data):
    with sse_lock:
        for q in sse_clients:
            try:
                q.put_nowait(data)
            except:
                pass

# -------------------------
# TG NAME LOOKUP
# -------------------------
tg_cache_bm   = {}
tg_cache_tgif = {}

# current_mode is updated by get_status() based on service state (not ABInfo).
# get_active_mode() reads it so callers never need to shell out themselves.
current_mode = "TGIF"

def load_tg_names():
    global tg_cache_bm, tg_cache_tgif
    fresh_bm, fresh_tgif = {}, {}

    try:
        with open(TGLIST_BM) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split(';')
                if len(parts) >= 3:
                    fresh_bm[parts[0].strip()] = parts[2].strip()
    except Exception as e:
        print(f"Warning: could not load BM TG names: {e}")

    try:
        with open(TGLIST_TGIF) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or line.startswith('TG'):
                    continue
                parts = line.split(',', 1)
                if len(parts) >= 2:
                    fresh_tgif[parts[0].strip()] = parts[1].strip()
    except Exception as e:
        print(f"Warning: could not load TGIF TG names: {e}")

    try:
        with open(TGIF_NODE_LIST) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or line.startswith('TG'):
                    continue
                parts = line.split('|||', 1)
                if len(parts) >= 2:
                    tg_id = parts[0].strip()
                    name  = parts[1].strip()
                    if tg_id not in fresh_tgif and name:
                        fresh_tgif[tg_id] = name
    except Exception as e:
        print(f"Warning: could not load TGIF node list: {e}")

    if fresh_bm or fresh_tgif:
        tg_cache_bm   = fresh_bm
        tg_cache_tgif = fresh_tgif
        try:
            with open(TG_NAMES_CACHE, 'w') as f:
                json.dump({"bm": tg_cache_bm, "tgif": tg_cache_tgif}, f)
        except Exception as e:
            print(f"Warning: could not save TG names cache: {e}")
        print(f"Loaded {len(tg_cache_bm)} BM TGs, {len(tg_cache_tgif)} TGIF TGs from /tmp")
    else:
        try:
            with open(TG_NAMES_CACHE) as f:
                data = json.load(f)
            tg_cache_bm   = data.get("bm",   {})
            tg_cache_tgif = data.get("tgif", {})
            print(f"Loaded {len(tg_cache_bm)} BM TGs, {len(tg_cache_tgif)} TGIF TGs from local cache")
        except Exception as e:
            print(f"Warning: no TG names available ({e})")

def get_active_mode():
    return current_mode

def _tg_norm(tg_id):
    s = str(tg_id).strip()
    return str(int(s)) if s.isdigit() else s

def lookup_tg(tg_id):
    mode = get_active_mode()
    if mode == "BrandMeister" and not tg_cache_bm:
        load_tg_names()
    elif mode != "BrandMeister" and not tg_cache_tgif:
        load_tg_names()
    tg = _tg_norm(tg_id)
    if mode == "BrandMeister":
        return tg_cache_bm.get(tg, '')
    else:
        return tg_cache_tgif.get(tg, '')

def lookup_tg_by_source(tg_id, source):
    tg = _tg_norm(tg_id)
    if source == 'BM':
        return tg_cache_bm.get(tg, '')
    return tg_cache_tgif.get(tg, '')

# -------------------------
# DMR ID LOOKUP
# -------------------------
dmrid_cache = {}

def load_dmr_ids():
    global dmrid_cache
    dmrid_cache = {}
    try:
        with open(DMRIDS_FILE, errors='replace') as f:
            for line in f:
                parts = line.strip().split(None, 2)
                if len(parts) >= 2:
                    dmrid_cache[parts[0]] = parts[1]
    except Exception as e:
        print(f"Warning: could not load DMR IDs: {e}")

def lookup_dmrid(dmr_id):
    if not dmrid_cache:
        load_dmr_ids()
    return dmrid_cache.get(str(dmr_id), str(dmr_id))

# -------------------------
# CURRENT TX FROM LOG
# -------------------------
def get_current_tx_from_log():
    today = datetime.now().strftime('%Y-%m-%d')
    mode  = get_active_mode()

    if mode == "BrandMeister":
        log_path     = '/var/log/dvswitch/STFU.log'
        pattern      = r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*src\s*=\s*(\d+).*dst\s*=\s*(\d+)'
        use_callsign = False
    else:
        log_path     = f'/var/log/mmdvm/MMDVM_Bridge-{today}.log'
        pattern      = r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*voice header from (\S+) to TG (\d+)'
        use_callsign = True

    try:
        result = subprocess.run(
            ['tail', '-n', '50', log_path],
            capture_output=True, timeout=3
        )
        text = result.stdout.decode('utf-8', errors='replace')
        for line in reversed(text.splitlines()):
            m = re.search(pattern, line)
            if m:
                if use_callsign:
                    tg = m.group(3)
                    return {"time": m.group(1), "callsign": m.group(2),
                            "dmr_id": "", "tg": tg, "tg_name": lookup_tg(tg)}
                else:
                    dmr_id = m.group(2)
                    tg     = m.group(3)
                    return {"time": m.group(1), "callsign": lookup_dmrid(dmr_id),
                            "dmr_id": dmr_id, "tg": tg, "tg_name": lookup_tg(tg)}
    except Exception as e:
        print(f"Log read error {log_path}: {e}")

    return {"callsign": "", "dmr_id": "", "tg": "", "tg_name": ""}

# -------------------------
# USRP LISTENER
# -------------------------
USRP_MAGIC = b'USRP'

def parse_usrp(data):
    if len(data) < 32 or data[:4] != USRP_MAGIC:
        return None
    return {
        "seq":     struct.unpack_from('>I', data, 4)[0],
        "tg":      struct.unpack_from('>I', data, 8)[0],
        "ptt":     struct.unpack_from('>I', data, 12)[0],
        "type":    struct.unpack_from('>I', data, 16)[0],
        "mpxid":   struct.unpack_from('>I', data, 20)[0],
        "payload": data[32:]
    }

def send_registration():
    sock  = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    frame = struct.pack('>4sIIIII', USRP_MAGIC, 0, 0, 0, 0, 0) + bytes(4) + bytes(320)
    sock.sendto(frame, (USRP_HOST, USRP_PORT))
    sock.close()
    usrp_state["last_reg_sent"] = time.time()


def usrp_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('0.0.0.0', USRP_LISTEN))
    sock.settimeout(1.0)
    print(f"USRP listener started on port {USRP_LISTEN}")

    last_reg = 0
    last_ptt = 0

    while True:
        now = time.time()

        if now - last_reg > 30:
            try:
                send_registration()
            except Exception as e:
                print(f"Registration error: {e}")
            last_reg = now

        if usrp_state["connected"] and (now - usrp_state["last_packet"]) > 35:
            usrp_state["connected"]  = False
            usrp_state["registered"] = False
            print("USRP connection lost")

        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except Exception as e:
            print(f"USRP recv error: {e}")
            continue

        frame = parse_usrp(data)
        if not frame:
            continue

        usrp_state["last_packet"]    = time.time()
        usrp_state["last_connected"] = time.time()
        if not usrp_state["connected"]:
            usrp_state["connected"]  = True
            usrp_state["registered"] = True
            print(f"USRP connected from {addr}")

        if frame['ptt'] == 1 and last_ptt != 1:
            last_ptt = 1
            clear_tx_gen[0] += 1          # cancel any pending clear_tx
            time.sleep(0.2)
            tx_info  = get_current_tx_from_log()
            dmr_id   = tx_info.get('dmr_id', '')
            callsign = tx_info.get('callsign', '') or (lookup_dmrid(dmr_id) if dmr_id else 'UNKNOWN')
            tg       = tx_info.get('tg', '')
            tg_name  = tx_info.get('tg_name', '') or lookup_tg(tg)
            active_tx.update({
                "active": True, "callsign": callsign, "dmr_id": dmr_id,
                "tg": tg, "tg_name": tg_name,
                "started": datetime.now().strftime("%H:%M:%S"),
            })
            push_event({"event": "tx_start", **active_tx})

        elif frame['ptt'] == 0 and last_ptt != 0:
            last_ptt = 0
            clear_tx_gen[0] += 1
            my_gen = clear_tx_gen[0]
            def clear_tx(gen=my_gen):
                time.sleep(3)
                if clear_tx_gen[0] != gen:
                    return          # PTT came back up — don't clear
                active_tx.update({
                    "active": False, "callsign": "", "dmr_id": "",
                    "tg": "", "tg_name": "", "started": "",
                })
                push_event({"event": "tx_end"})
            threading.Thread(target=clear_tx, daemon=True).start()

# -------------------------
# HELPERS
# -------------------------
def run(cmd):
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
        return (result.stdout + result.stderr).strip()
    except subprocess.TimeoutExpired:
        return "ERROR: timeout"
    except Exception as e:
        return f"ERROR: {e}"

def require_key():
    """Return a 403 response if the X-Api-Key header doesn't match API_KEY, else None."""
    if not API_KEY:
        return jsonify({'ok': False, 'message': 'API_KEY not configured on server'}), 403
    if request.headers.get('X-Api-Key') != API_KEY:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 403
    return None


def svc(name):
    result = run(f"systemctl is-active {name}")
    return "RUNNING" if result.strip() == "active" else "STOPPED"

def get_svc_uptime(name):
    try:
        r = subprocess.run(
            ['systemctl', 'show', name, '--property=ActiveEnterTimestamp'],
            capture_output=True, text=True, timeout=5
        )
        ts = r.stdout.strip().split('=', 1)[-1].strip()
        # "Wed 2024-01-01 14:32:00 UTC" → "2024-01-01 14:32:00"
        parts = ts.split()
        if len(parts) >= 3 and parts[1] != 'n/a':
            return f"{parts[1]} {parts[2]}"
    except Exception:
        pass
    return ''

def get_log_path(log_key):
    pattern = LOG_FILES.get(log_key, '')
    today   = datetime.now().strftime('%Y-%m-%d')
    return pattern.replace('{date}', today)

# -------------------------
# STATUS
# -------------------------
def get_status():
    global current_mode
    tg, call, tg_name = "N/A", "", ""
    status_source = "live"

    # Pre-compute service states first — they determine mode reliably.
    # STFU running → BrandMeister stack; MMDVM Bridge running → TGIF stack.
    svc_stfu   = svc("stfu.service")
    svc_mmdvm  = svc("mmdvm_bridge.service")
    svc_analog = svc("analog_bridge.service")
    svc_ysf_gw = svc("ysf_gateway.service")
    svc_ysf_ab = svc("analog_bridge_ysf.service")

    if svc_stfu == "RUNNING":
        mode = "BrandMeister"
    elif svc_mmdvm == "RUNNING":
        mode = "TGIF"
    else:
        # Neither service is up — keep the last known mode so lookups stay correct
        mode = current_mode

    # Update the global so get_active_mode() / lookup_tg() pick it up immediately
    current_mode = mode

    # Read TG/call from ABInfo. Also read the TLV rx_port as a first-pass signal
    # for which server Analog_Bridge is wired to.
    ab_actual_network = "unknown"
    try:
        with open(ABINFO_ACTIVE) as f:
            abinfo = json.load(f)
        tg      = str(abinfo.get('digital', {}).get('tg', 'N/A'))
        call    = abinfo.get('digital', {}).get('call', '')
        tg_name = lookup_tg(tg)
        rx_port = abinfo.get('tlv', {}).get('rx_port', '')
        ab_actual_network = "TGIF" if rx_port == "31100" else ("BM" if rx_port == "36100" else "unknown")
    except Exception:
        # ABInfo unreadable — fall back to what the user last explicitly tuned
        status_source = "cached"
        if last_state.get("tg"):
            tg      = last_state["tg"]
            tg_name = last_state.get("tg_name") or lookup_tg(tg)

    # Scan the MMDVM_Bridge log for:
    #   1. "Logged into the master successfully: <server>" — actual connected network.
    #   2. "to TG <N>" from received traffic — fallback TG when AB log is unavailable.
    #   3. "exportTG -> <N>" — startup subscription (only logged once at startup).
    mmdvm_log_tg        = ""  # most recent TG from received traffic (within 15 min)
    mmdvm_export_tg     = ""  # current subscription / last tune
    now_ts = datetime.now()
    try:
        today = datetime.now().strftime('%Y-%m-%d')
        mmdvm_log = f'/var/log/mmdvm/MMDVM_Bridge-{today}.log'
        r = subprocess.run(['tail', '-300', mmdvm_log], capture_output=True, text=True, timeout=3)
        found_server     = False
        found_traffic_tg = False
        found_export_tg  = False
        for line in reversed(r.stdout.splitlines()):
            if not found_server and 'Logged into the master successfully' in line:
                addr = line.split('Logged into the master successfully')[-1].strip().lstrip(':').strip()
                if 'tgif' in addr.lower():
                    ab_actual_network = "TGIF"
                elif 'brandmeister' in addr.lower():
                    ab_actual_network = "BM"
                found_server = True
            if not found_traffic_tg and 'to TG ' in line:
                m = re.search(r'to TG\s+(\d+)', line)
                ts = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', line)
                if m and ts:
                    try:
                        age = (now_ts - datetime.strptime(ts.group(1), '%Y-%m-%d %H:%M:%S')).total_seconds()
                        if age < 900:  # 15-minute window
                            mmdvm_log_tg = m.group(1)
                            found_traffic_tg = True
                    except ValueError:
                        pass
            if not found_export_tg and 'exportTG ->' in line:
                m = re.search(r'exportTG\s*->\s*(\d+)', line)
                if m:
                    mmdvm_export_tg = m.group(1)
                    found_export_tg = True
            if found_server and found_traffic_tg and found_export_tg:
                break
    except Exception:
        pass

    # TG priority: Analog_Bridge log txTg > MMDVM_Bridge received traffic > ABInfo.
    # AB writes "txTg=: <N>" on every dvswitch.sh tune call — accurate for explicit
    # tunes.  Exception: connectTGIF.sh ends with "dvswitch.sh tune 3223583" (the
    # local radio ID), so 3223583 in the AB log is a connection-time artifact, not
    # a real subscription.  When AB log shows the home ID, fall through to the
    # MMDVM_Bridge received-traffic TG which reflects what TGIF is actually routing.
    TGIF_HOME_TG = '3223583'
    ab_log_tg = ""
    try:
        r = subprocess.run(['tail', '-50', AB_LOG], capture_output=True, text=True, timeout=3)
        for line in reversed(r.stdout.splitlines()):
            m = re.search(r'txTg=:\s*(\d+)', line)
            if m:
                ab_log_tg = m.group(1)
                break
    except Exception:
        pass

    if ab_log_tg and ab_log_tg != TGIF_HOME_TG:
        tg      = ab_log_tg
        tg_name = lookup_tg(tg)
    elif mmdvm_log_tg:
        tg      = mmdvm_log_tg
        tg_name = lookup_tg(tg)
    elif tg in ('', '0', 'N/A') and ab_log_tg:
        tg      = ab_log_tg
        tg_name = lookup_tg(tg)

    # YSF gateway linkage: scan the tail of today's YSFGateway log for the most
    # YSFGateway logs link/disconnect events only to the systemd journal, not to
    # the YSFGateway-{date}.log file (which only captures reflector list reloads).
    # Query the journal for the most recent link or disconnect event.
    ysf_gw_linked = False
    try:
        r = subprocess.run(
            ['journalctl', '-u', 'ysf_gateway.service', '-u', 'ysfgateway.service',
             '--no-pager', '--since', '2 days ago', '--output=cat'],
            capture_output=True, text=True, timeout=5
        )
        matches = [l for l in r.stdout.splitlines()
                   if 'Linked to' in l or 'Closing YSF network' in l or 'Disconnecting' in l]
        if matches:
            ysf_gw_linked = 'Linked to' in matches[-1]
    except Exception:
        pass

    if mode == "BrandMeister":
        connected_since = get_svc_uptime("stfu.service")
        core_up = svc_stfu == "RUNNING" and svc_analog == "RUNNING"
    else:
        connected_since = get_svc_uptime("mmdvm_bridge.service")
        core_up = svc_mmdvm == "RUNNING" and svc_analog == "RUNNING"

    # Connection state: answers "am I tuned or just quiet?"
    if active_tx["active"]:
        conn_state = "rx"           # audio actively flowing
    elif usrp_state["connected"] and core_up:
        conn_state = "idle"         # tuned and ready, no traffic
    elif core_up:
        conn_state = "starting"     # services up, USRP not yet connected
    else:
        conn_state = "offline"      # radio stack is down

    ysf_core_up = (svc_ysf_gw == "RUNNING" and svc_ysf_ab == "RUNNING")
    if ysf_relay_state["connected"] and ysf_core_up:
        ysf_conn_state = "idle"
    elif ysf_core_up:
        ysf_conn_state = "starting"
    else:
        ysf_conn_state = "offline"

    return {
        "mode":             mode,
        "tg":               tg,
        "tg_name":          tg_name,
        "call":             call,
        "connected_since":  connected_since,
        "svc_stfu":         svc_stfu,
        "svc_mmdvm":        svc_mmdvm,
        "svc_analog":       svc_analog,
        "usrp_connected":       usrp_state["connected"],
        "usrp_ever_connected":  usrp_state["last_connected"] > 0,
        "usrp_registered":      usrp_state["registered"],
        "status_source":    status_source,
        "conn_state":           conn_state,
        "ysf_conn_state":       ysf_conn_state,
        "ab_actual_network":    ab_actual_network,
        "ysf_gw_linked":        ysf_gw_linked,
        "last_tg":          last_state.get("tg", ""),
        "last_tg_name":     last_state.get("tg_name", ""),
        "last_network":     last_state.get("network", ""),
    }

# -------------------------
# LAST HEARD
# -------------------------
def get_last_heard():
    results = []
    today   = datetime.now().strftime('%Y-%m-%d')

    mmdvm_log = f'/var/log/mmdvm/MMDVM_Bridge-{today}.log'
    try:
        result = subprocess.run(
            ['grep', '-E', 'received network voice header', mmdvm_log],
            capture_output=True, timeout=5
        )
        text = result.stdout.decode('utf-8', errors='replace')
        for line in text.splitlines():
            m = re.search(
                r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*voice header from (\S+) to TG (\d+)', line)
            if m:
                tg = m.group(3)
                results.append({
                    "time": m.group(1), "callsign": m.group(2), "dmr_id": "",
                    "tg": tg,
                    "tg_name": lookup_tg_by_source(tg, 'TGIF'),
                    "source": "TGIF"
                })
    except Exception as e:
        print(f"MMDVM log error: {e}")

    ab_log = f'/var/log/dvswitch/Analog_Bridge-{today}.log'
    try:
        result = subprocess.run(
            ['grep', '-E', 'Begin TX', ab_log],
            capture_output=True, timeout=5
        )
        text = result.stdout.decode('utf-8', errors='replace')
        for line in text.splitlines():
            m = re.search(
                r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*src=(\d+).*dst=(\d+)', line)
            if m:
                dmr_id = m.group(2)
                tg     = m.group(3)
                results.append({
                    "time": m.group(1), "callsign": lookup_dmrid(dmr_id),
                    "dmr_id": dmr_id, "tg": tg,
                    "tg_name": lookup_tg_by_source(tg, 'TGIF'),
                    "source": "TGIF"
                })
    except Exception as e:
        print(f"AB log error: {e}")

    stfu_log = '/var/log/dvswitch/STFU.log'
    try:
        result = subprocess.run(
            ['grep', '-E', 'ODMR Begin Tx', stfu_log],
            capture_output=True, timeout=5
        )
        text = result.stdout.decode('utf-8', errors='replace')
        for line in text.splitlines():
            m = re.search(
                r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*src\s*=\s*(\d+).*dst\s*=\s*(\d+)', line)
            if m:
                dmr_id = m.group(2)
                tg     = m.group(3)
                results.append({
                    "time": m.group(1), "callsign": lookup_dmrid(dmr_id),
                    "dmr_id": dmr_id, "tg": tg,
                    "tg_name": lookup_tg_by_source(tg, 'BM'),
                    "source": "BM"
                })
    except Exception as e:
        print(f"STFU log error: {e}")

    results.sort(key=lambda x: x['time'], reverse=True)
    return results[:20]

# -------------------------
# LAST TUNED STATE
# -------------------------
last_state = {"tg": "", "tg_name": "", "network": "", "time": ""}

def load_last_state():
    global last_state
    try:
        with open(LAST_STATE_FILE) as f:
            last_state.update(json.load(f))
        print(f"Last state loaded: {last_state['network']} TG {last_state['tg']}")
    except:
        pass

def save_last_state():
    try:
        with open(LAST_STATE_FILE, 'w') as f:
            json.dump(last_state, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save last state: {e}")

# -------------------------
# FAVORITES & TUNE HISTORY
# -------------------------
favorites_lock    = threading.Lock()
as_favorites_lock = threading.Lock()
tune_history      = []

def load_as_favorites():
    try:
        with open(AS_FAVORITES_FILE) as f:
            return json.load(f)
    except:
        return []

def save_as_favorites(data):
    try:
        with open(AS_FAVORITES_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save Allstar favorites: {e}")

as_favorites = load_as_favorites()
HISTORY_MAX    = 20

def load_favorites():
    try:
        with open(FAVORITES_FILE) as f:
            data = json.load(f)
        return {"BM": data.get("BM", []), "TGIF": data.get("TGIF", [])}
    except:
        return {"BM": [], "TGIF": []}

def save_favorites(data):
    try:
        with open(FAVORITES_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save favorites: {e}")

favorites = load_favorites()

# -------------------------
# ALLSTAR / IAX2
# -------------------------
ALLSTAR_STATE_FILE = os.path.join(os.path.dirname(__file__), 'allstar_state.json')

def _load_allstar_state():
    try:
        with open(ALLSTAR_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def _save_allstar_state(data):
    try:
        with open(ALLSTAR_STATE_FILE, 'w') as f:
            json.dump(data, f)
    except Exception as e:
        print(f"Warning: could not save allstar state: {e}")



class AllstarManager:
    def __init__(self):
        self.client            = None
        self._ws_qs            = []
        self._lock             = threading.Lock()
        self._last_audio       = 0.0
        self.linked_nodes      = []   # all connected nodes from rpt nodes (AMI)
        self.lstats_links      = []   # direct links only from rpt lstats: [{node, direction}]
        self.direct_links      = []   # dispatcher-managed explicit links (persisted)
        self._last_text_frames = []   # rolling buffer of last 20 TEXT frames for debug
        self._node_poll_stop   = threading.Event()
        self._ami_last_error   = ''
        self._last_node        = None  # node used in last connect(); used for auto-reconnect
        self._user_disconnect  = False # True when disconnect() was called by the user

    def _node_poll_loop(self, node: str):
        """Poll connected nodes via Asterisk AMI every 10 seconds."""
        self._node_poll_stop.clear()
        if not ALLSTAR_AMI_SECRET:
            return
        # Short initial delay so the IAX2 connection stabilises, then poll immediately.
        if self._node_poll_stop.wait(2):
            return
        first = True
        while True:
            if not first and self._node_poll_stop.wait(10):
                break
            first = False
            if not self.client or self.client.state != 'connected':
                continue
            result = self._ami_query_nodes(node)
            if result is not None:
                self.linked_nodes = result
            lstats = self._ami_query_lstats(node)
            if lstats is not None:
                self.lstats_links = lstats

    def _ami_query_nodes(self, node: str):
        """One-shot AMI TCP query: 'rpt show nodes NODE'. Returns list or None on error."""
        self._ami_last_error = ''
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            app.logger.warning(f'AMI connecting to {ALLSTAR_HOST}:{ALLSTAR_AMI_PORT}')
            s.connect((ALLSTAR_HOST, ALLSTAR_AMI_PORT))
            app.logger.warning('AMI connected, reading banner')
            # Read banner: "Asterisk Call Manager/X.Y\r\n"
            banner = s.recv(256)
            app.logger.warning(f'AMI banner: {banner!r}')
            s.sendall((
                f'Action: Login\r\nUsername: {ALLSTAR_AMI_USER}\r\n'
                f'Secret: {ALLSTAR_AMI_SECRET}\r\n\r\n'
            ).encode())
            app.logger.warning('AMI login sent, reading response')
            buf = b''
            while b'Response:' not in buf:
                chunk = s.recv(2048)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 4096:
                    break
            app.logger.warning(f'AMI login response: {buf!r}')
            if b'Response: Success' not in buf:
                self._ami_last_error = f'login failed: {buf.decode("utf-8", errors="replace")[:200]}'
                app.logger.warning(f'AMI login failed: {buf!r}')
                s.close()
                return None
            s.sendall((
                f'Action: Command\r\nCommand: rpt nodes {node}\r\n\r\n'
            ).encode())
            app.logger.warning('AMI command sent, reading output')
            out = b''
            s.settimeout(2)
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    chunk = s.recv(2048)
                except socket.timeout:
                    # Short read timeout — stop if we have a complete response
                    if out and (b'--END COMMAND--' in out or out.endswith(b'\r\n\r\n')):
                        break
                    if out:
                        # Give it one more second then stop
                        deadline = min(deadline, time.time() + 1)
                    continue
                if not chunk:
                    break
                out += chunk
                if b'--END COMMAND--' in out or len(out) > 32768:
                    break
            app.logger.warning(f'AMI command output ({len(out)}b): {out!r}')
            try:
                s.sendall(b'Action: Logoff\r\n\r\n')
            except Exception:
                pass
            s.close()
            text = out.decode('utf-8', errors='replace')
            nodes, seen = [], set()
            # ASL3: "Output: T1006, T2434, T28528" — strip the AMI prefix, then
            # find every M+digits token (word boundary keeps TKG5KYM callsigns out)
            clean = re.sub(r'Output:\s*', ' ', text)
            for m in re.finditer(r'\b([RTMLrtm])(\d{4,7})\b', clean):
                mode, num = m.group(1).upper(), m.group(2)
                if num != node and num not in seen:
                    seen.add(num)
                    nodes.append({'node': num, 'mode': mode})
            # Fallback: older ASL "49172(T)" format
            if not nodes:
                for m in re.finditer(r'\b(\d{4,7})\(([RTMLrtm])\)', text):
                    num, mode = m.group(1), m.group(2).upper()
                    if num != node and num not in seen:
                        seen.add(num)
                        nodes.append({'node': num, 'mode': mode})
            return nodes
        except Exception as e:
            self._ami_last_error = str(e)
            app.logger.warning(f'AMI query: {e}')
            return None

    def _ami_raw_cmd(self, cmd: str) -> str:
        """Run a single AMI Command action and return raw text output."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect((ALLSTAR_HOST, ALLSTAR_AMI_PORT))
            s.recv(256)
            s.sendall((
                f'Action: Login\r\nUsername: {ALLSTAR_AMI_USER}\r\n'
                f'Secret: {ALLSTAR_AMI_SECRET}\r\n\r\n'
            ).encode())
            buf = b''
            while b'Response:' not in buf:
                chunk = s.recv(2048)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 4096:
                    break
            if b'Response: Success' not in buf:
                s.close()
                return f'login failed: {buf.decode("utf-8", errors="replace")[:200]}'
            s.sendall(f'Action: Command\r\nCommand: {cmd}\r\n\r\n'.encode())
            out = b''
            s.settimeout(2)
            deadline = time.time() + 8
            while time.time() < deadline:
                try:
                    chunk = s.recv(2048)
                except socket.timeout:
                    if out:
                        break
                    continue
                if not chunk:
                    break
                out += chunk
                if b'--END COMMAND--' in out or len(out) > 32768:
                    break
            try:
                s.sendall(b'Action: Logoff\r\n\r\n')
            except Exception:
                pass
            s.close()
            return out.decode('utf-8', errors='replace')
        except Exception as e:
            return f'error: {e}'

    def _ami_query_lstats(self, node: str):
        """Parse rpt lstats for direct links: [{node, direction}] or None on error."""
        text = self._ami_raw_cmd(f'rpt lstats {node}')
        if text.startswith('error:'):
            return None
        result, seen = [], set()
        for line in text.splitlines():
            # Lines arrive as "Output: 49172     209.112.244.28      0   OUT   ..."
            # Use search (not match) so the Output: prefix is skipped automatically.
            m = re.search(r'\b(\d{4,7})\s+\S+\s+\d+\s+(OUT|IN)\b', line)
            if m:
                num, direction = m.group(1), m.group(2)
                if num not in seen:
                    seen.add(num)
                    result.append({'node': num, 'direction': direction})
        return result

    def _on_audio(self, pcm: bytes):
        # Only mark active when amplitude exceeds the silence/comfort-noise floor.
        # Asterisk 18+ sends continuous silence frames; without this check the RX
        # pill would flash constantly even when nobody is transmitting.
        n = len(pcm) // 2
        if n:
            samples = struct.unpack_from(f'<{n}h', pcm)
            if any(abs(s) > 500 for s in samples):
                self._last_audio = time.time()
        with self._lock:
            dead = []
            for q in self._ws_qs:
                try:
                    q.put_nowait(pcm)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._ws_qs.remove(q)

    def _on_text(self, msg: str):
        self._last_text_frames.append(msg)
        if len(self._last_text_frames) > 20:
            self._last_text_frames.pop(0)

        if msg.startswith('L '):
            # ASL1/2: complete snapshot — 'L R556981,T556982,...' or 'L ' for empty
            raw = msg[2:].strip()
            nodes = []
            if raw:
                for part in raw.split(','):
                    part = part.strip()
                    if not part:
                        continue
                    mode   = part[0] if part else '?'
                    number = part[1:].strip()
                    if number.isdigit():
                        nodes.append({'node': number, 'mode': mode})
            self.linked_nodes = nodes

        elif msg.startswith('T '):
            # ASL3 TEXT frame events
            parts = msg.split(None, 2)
            if len(parts) == 3:
                sub_parts = parts[2].split(',')
                event = sub_parts[0]
                if event == 'CONNECTED' and len(sub_parts) >= 3:
                    # T <node> CONNECTED,<local>,<remote>
                    remote = sub_parts[2].strip()
                    if remote.isdigit() and remote != self.client.node:
                        if not any(n['node'] == remote for n in self.linked_nodes):
                            self.linked_nodes.append({'node': remote, 'mode': 'T'})
                elif event == 'REMDISC' and len(sub_parts) >= 2:
                    # T <node> REMDISC,<remote>
                    remote = sub_parts[1].strip()
                    self.linked_nodes = [n for n in self.linked_nodes if n['node'] != remote]
                elif event == 'STATUS':
                    # T <node> STATUS,<node>,<code>,<M><nodenum>,...
                    # Response to *70 (ilink,5) — full snapshot of connected nodes
                    nodes = []
                    for field in sub_parts[3:]:
                        m = re.match(r'^([RTMLrtml])(\d{4,7})$', field.strip())
                        if m:
                            nodes.append({'node': m.group(2), 'mode': m.group(1).upper()})
                    self.linked_nodes = nodes

    def _on_state_change(self, state, msg):
        """IAX2 state callback — push SSE update and schedule auto-reconnect on drop."""
        push_event({'event': 'allstar_state', **self.status})
        if state in ('idle', 'error') and not self._user_disconnect and self._last_node:
            app.logger.warning(f'Allstar: connection dropped ({state}: {msg}), reconnecting in 10s')
            def _reconnect():
                time.sleep(10)
                if not self._user_disconnect and (not self.client or
                        self.client.state not in ('connecting', 'connected')):
                    app.logger.warning(f'Allstar: auto-reconnecting to {self._last_node}')
                    self.connect(self._last_node)
            threading.Thread(target=_reconnect, daemon=True, name='allstar-reconnect').start()

    def connect(self, node=None):
        if self.client and self.client.state in ('connecting', 'connected'):
            return False, 'Already connected'
        node = str(node or ALLSTAR_NODE).strip()
        if not node:
            return False, 'No node number configured'
        self._last_node       = node
        self._user_disconnect = False
        self.linked_nodes  = []
        self.lstats_links  = []
        self._set_direct_links([])
        self.client = IAX2Client(
            ALLSTAR_HOST, ALLSTAR_PORT, ALLSTAR_USER, ALLSTAR_SECRET, node,
            context=ALLSTAR_CONTEXT, local_port=ALLSTAR_LOCAL_PORT
        )
        self.client.on_audio(self._on_audio)
        self.client.on_text(self._on_text)
        self.client.on_state_change(self._on_state_change)
        self.client.connect()
        t = threading.Thread(target=self._node_poll_loop, args=(node,),
                             daemon=True, name='allstar-node-poll')
        t.start()
        return True, f'Connecting to node {node}...'

    def disconnect(self):
        self._user_disconnect = True
        self._node_poll_stop.set()
        if self.client:
            self.client.disconnect()
            self.client = None
        self.lstats_links = []
        self._set_direct_links([])

    def reset_voice_ts(self):
        if self.client:
            self.client.reset_voice_ts()

    def send_voice(self, pcm_bytes: bytes):
        if self.client and self.client.state == 'connected':
            self.client.send_voice(pcm_bytes)

    def add_direct_link(self, node: str):
        if node not in self.direct_links:
            self.direct_links.append(node)
        _save_allstar_state({'direct_links': self.direct_links})

    def remove_direct_link(self, node: str):
        self.direct_links = [n for n in self.direct_links if n != node]
        _save_allstar_state({'direct_links': self.direct_links})

    def _set_direct_links(self, nodes: list):
        self.direct_links = nodes
        _save_allstar_state({'direct_links': self.direct_links})

    @property
    def status(self):
        if not self.client:
            return {'state': 'idle', 'node': '', 'error': '', 'active': False,
                    'direct_links': self.direct_links, 'linked_nodes': self.linked_nodes,
                    'lstats_links': self.lstats_links}
        active = (self.client.state == 'connected' and
                  time.time() - self._last_audio < 0.6)
        return {
            'state':        self.client.state,
            'node':         self.client.node,
            'error':        self.client.error_msg,
            'active':       active,
            'direct_links': self.direct_links,
            'linked_nodes': self.linked_nodes,
            'lstats_links': self.lstats_links,
        }

    def send_dtmf(self, digits: str, inter_digit: float = 0.0):
        if not self.client or self.client.state != 'connected':
            raise RuntimeError('Not connected to Allstar')
        self.client.send_dtmf(digits, inter_digit=inter_digit)

    def send_radio_key(self, key: bool):
        if not self.client or self.client.state != 'connected':
            raise RuntimeError('Not connected to Allstar')
        self.client.send_radio_key(key)

    def add_listener(self, q):
        with self._lock:
            self._ws_qs.append(q)

    def remove_listener(self, q):
        with self._lock:
            if q in self._ws_qs:
                self._ws_qs.remove(q)


allstar_mgr = AllstarManager()

# -------------------------
# SDR SCANNER RELAY
# -------------------------
import urllib.request
import urllib.error

_sdr_state = {
    'connected':      False,
    'freq':           None,
    'label':          None,
    'active':         False,
    'db':             None,
    'holdFreq':       None,
    'channels':       {},   # merged: freq -> {label, squelch_rms, gain, pl, bank, modulation, bandwidth, hp_filter}
    'skipped':        [],
    'banks':          {},   # bank_name -> bool (enabled)
    'defaultSquelch': None,
    'defaultGain':    None,
}
_sdr_state_lock    = threading.Lock()
_sdr_proxy_samples = 0          # cumulative PCM samples sent to browser (reset on reconnect)
_sdr_proxy_lock    = threading.Lock()

def _sdr_ws_url():
    base = SDR_SCANNER_URL.rstrip('/')
    return base.replace('http://', 'ws://').replace('https://', 'wss://') + '/ws'

def _sdr_api_url(path):
    return SDR_SCANNER_URL.rstrip('/') + path

def _sdr_relay_loop():
    """Background thread: connects to scanner /ws, relays events into dispatcher SSE."""
    import json as _json
    # Use websocket-client if available, else simple HTTP upgrade
    try:
        import websocket as _ws_lib
        _HAS_WS = True
    except ImportError:
        _HAS_WS = False

    while True:
        if not _HAS_WS:
            time.sleep(30)
            continue
        try:
            ws = _ws_lib.WebSocketApp(
                _sdr_ws_url(),
                on_open=_sdr_on_open,
                on_message=_sdr_on_message,
                on_close=_sdr_on_close,
                on_error=_sdr_on_error,
            )
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception as e:
            print(f'SDR relay error: {e}')
        with _sdr_state_lock:
            _sdr_state['connected'] = False
        push_event({'event': 'sdr_state', **_sdr_state_snapshot()})
        time.sleep(5)

def _sdr_state_snapshot():
    with _sdr_state_lock:
        return dict(_sdr_state)

def _sdr_on_open(ws):
    with _sdr_state_lock:
        _sdr_state['connected'] = True
    push_event({'event': 'sdr_state', **_sdr_state_snapshot()})

def _sdr_on_close(ws, code, msg):
    with _sdr_state_lock:
        _sdr_state['connected'] = False
        _sdr_state['active']    = False
    push_event({'event': 'sdr_state', **_sdr_state_snapshot()})

def _sdr_on_error(ws, err):
    pass  # reconnect handled by run_forever restart

def _sdr_merge_channels(labels, csq, cgain, cpl, cbank, cmod, cbw, chpf):
    """Merge the scanner's separate channel dicts into one object per freq."""
    merged = {}
    for freq, lbl in labels.items():
        entry = {'label': lbl if isinstance(lbl, str) else (lbl.get('label', freq) if isinstance(lbl, dict) else freq)}
        if freq in csq:
            entry['squelch_rms'] = csq[freq]
        if freq in cgain:
            entry['gain'] = cgain[freq]
        if freq in cpl and cpl[freq]:
            entry['pl'] = cpl[freq]
        if freq in cbank and cbank[freq]:
            entry['bank'] = cbank[freq]
        if freq in cmod and cmod[freq]:
            entry['modulation'] = cmod[freq]
        if freq in cbw and cbw[freq]:
            entry['bandwidth'] = cbw[freq]
        if freq in chpf and chpf[freq]:
            entry['hp_filter'] = chpf[freq]
        merged[freq] = entry
    return merged

def _sdr_on_message(ws, raw):
    import json as _json
    try:
        m = _json.loads(raw)
    except Exception:
        return
    t = m.get('type', '')
    with _sdr_state_lock:
        if t == 'freq_change':
            _sdr_state['freq']  = m.get('freq')
            _sdr_state['label'] = m.get('label') or m.get('freq')
            _sdr_state['active'] = False
        elif t == 'freq_clear':
            _sdr_state['active'] = False
            _sdr_state['db']     = None
        elif t == 'signal':
            _sdr_state['active'] = m.get('active', False)
            _sdr_state['db']     = m.get('db')
        elif t in ('channels_update', 'state'):
            # 'state' arrives on initial connect; 'channels_update' on changes.
            if t == 'state':
                streams = m.get('streams', [])
                src = streams[0] if streams else m
            else:
                src = m
            labels  = src.get('channels', {})
            csq     = src.get('channelSquelch',    {})
            cgain   = src.get('channelGain',        {})
            cpl     = src.get('channelPL',          {})
            cbank   = src.get('channelBank',        {})
            cmod    = src.get('channelModulation',  {})
            cbw     = src.get('channelBandwidth',   {})
            chpf    = src.get('channelHpFilter',    {})
            _sdr_state['channels']       = _sdr_merge_channels(labels, csq, cgain, cpl, cbank, cmod, cbw, chpf)
            _sdr_state['skipped']        = src.get('skipped', [])
            _sdr_state['holdFreq']       = src.get('holdFreq')
            _sdr_state['banks']          = src.get('banks', {})
            _sdr_state['defaultSquelch'] = src.get('defaultSquelch')
            _sdr_state['defaultGain']    = src.get('defaultGain')
            if t == 'state':
                active_freq = src.get('activeFreq')
                if active_freq:
                    _sdr_state['freq'] = active_freq
                    raw_label = labels.get(active_freq, active_freq)
                    if isinstance(raw_label, dict):
                        raw_label = raw_label.get('label', active_freq)
                    _sdr_state['label'] = raw_label
        elif t == 'hold_update':
            _sdr_state['holdFreq'] = m.get('holdFreq')
    push_event({'event': 'sdr_' + t, **m})

def _sdr_audio_stats_loop():
    """Emit sdr_audio_stats SSE event every second so the browser can measure lag."""
    while True:
        time.sleep(1)
        with _sdr_proxy_lock:
            samples = _sdr_proxy_samples
        if samples > 0:
            push_event({'event': 'sdr_audio_stats', 'out_samples': samples})

def _start_sdr_relay():
    try:
        import websocket  # noqa
    except ImportError:
        print('SDR relay disabled: install websocket-client (pip install websocket-client)')
        return
    t = threading.Thread(target=_sdr_relay_loop, daemon=True)
    t.start()
    threading.Thread(target=_sdr_audio_stats_loop, daemon=True, name='sdr-audio-stats').start()


# ── YSF audio relay ─────────────────────────────────────────────────────────
# One background thread reads the ysf_decoder HTTP WAV stream (/stream), strips
# the 44-byte WAV header, and fans out raw 16-bit PCM chunks to browser clients
# via queues.  Using the HTTP stream (not /ws/audio) avoids any binary-frame
# encoding issues in the websocket relay.

_YSF_WAV_HDR   = 44    # fixed-size RIFF/WAV header from ysf_decoder._wav_stream_header
_YSF_CHUNK     = 1920  # bytes — matches ysf_decoder CHUNK_SIZE (AUDIO_RATE*2*CHUNK_MS//1000)

class _YsfAudioRelay:
    def __init__(self):
        self._qs:   list[queue.Queue] = []
        self._lock  = threading.Lock()

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name='ysf-audio-relay').start()

    def _loop(self):
        import urllib.request
        url = YSF_DECODER_URL.rstrip('/') + '/stream'
        while True:
            try:
                req  = urllib.request.Request(url, headers={'Connection': 'keep-alive'})
                resp = urllib.request.urlopen(req, timeout=35)
                # Discard the WAV header so callers receive raw int16 PCM
                hdr = resp.read(_YSF_WAV_HDR)
                if len(hdr) < _YSF_WAV_HDR:
                    raise IOError('short WAV header')
                print(f'[YSF relay] connected to {url}')
                ysf_relay_state["connected"] = True
                while True:
                    chunk = resp.read(_YSF_CHUNK)
                    if not chunk:
                        break
                    if len(chunk) == _YSF_CHUNK:
                        self._broadcast(chunk)
            except Exception as e:
                print(f'[YSF relay] error: {e}')
            ysf_relay_state["connected"] = False
            time.sleep(3)

    def _broadcast(self, data: bytes):
        with self._lock:
            qs = list(self._qs)
        for q in qs:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def add_listener(self, q: queue.Queue):
        with self._lock:
            self._qs.append(q)

    def remove_listener(self, q: queue.Queue):
        with self._lock:
            if q in self._qs:
                self._qs.remove(q)

ysf_audio_relay = _YsfAudioRelay()


def tg_refresh_loop():
    while True:
        time.sleep(300)
        load_tg_names()

load_last_state()
load_tg_names()
load_dmr_ids()
usrp_thread      = threading.Thread(target=usrp_listener,  daemon=True)
tg_refresh_thread = threading.Thread(target=tg_refresh_loop, daemon=True)
usrp_thread.start()
tg_refresh_thread.start()
_start_sdr_relay()
ysf_audio_relay.start()

# -------------------------
# BANDWIDTH MONITOR
# -------------------------
_bw_rates  = {'rx': 0.0, 'tx': 0.0}  # bytes/sec, updated every second
_bw_prev   = {}

def _read_net_dev():
    totals = {}
    try:
        with open('/proc/net/dev') as f:
            for line in f:
                if ':' not in line:
                    continue
                iface, data = line.split(':', 1)
                iface = iface.strip()
                if iface == 'lo':
                    continue
                fields = data.split()
                totals[iface] = {'rx': int(fields[0]), 'tx': int(fields[8])}
    except Exception:
        pass
    return totals

def _bw_monitor_loop():
    global _bw_rates, _bw_prev
    while True:
        time.sleep(1)
        now = time.time()
        current = _read_net_dev()
        if _bw_prev:
            dt = now - _bw_prev.get('_time', now)
            if dt > 0:
                rx = tx = 0
                for iface, vals in current.items():
                    prev = _bw_prev.get(iface)
                    if prev:
                        rx += max(0, vals['rx'] - prev['rx'])
                        tx += max(0, vals['tx'] - prev['tx'])
                _bw_rates = {'rx': rx / dt, 'tx': tx / dt}
        _bw_prev = {**current, '_time': now}

threading.Thread(target=_bw_monitor_loop, daemon=True, name='bw-monitor').start()

HTML = '''
<!DOCTYPE html>
<html>
<head>
    <title>Radio Dispatcher</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <script type="text/javascript" src="/static/pcm-player.min.js"></script>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body { height: 100%; overflow: hidden; }
        /* ---- THEME VARIABLES ---- */
        body {
            --bg-body:        #0d0d0d;
            --bg-header:      #1a1a1a;
            --bg-panel:       #141414;
            --bg-header-bar:  #1a1a1a;
            --bg-input:       #111;
            --border:         #2a2a2a;
            --border-panel:   #1f1f1f;
            --border-subtle:  #222;
            --text-primary:   #ddd;
            --text-secondary: #bbb;
            --text-muted:     #888;
            --collapse-hover: #1f1f1f;
            --radius-panel:   6px;
            --panel-shadow:   none;
            --panel-blur:     none;
            --mob-bar-bg:      #111;
            --mob-bar-border:  #333;
            --mob-btn-bg:      #1a1a1a;
            --mob-btn-border:  #444;
            --mob-btn-color:   #aaa;
            --mob-active-bg:   #004d00;
            --mob-active-clr:  #7f7;
            --mob-active-bdr:  #009900;
        }
        body[data-theme="midnight"] {
            --bg-body:        #000000;
            --bg-header:      #0a0a0a;
            --bg-panel:       #0d0d0d;
            --bg-header-bar:  #0a0a0a;
            --bg-input:       #080808;
            --border:         #1a1a1a;
            --border-panel:   #1a1a1a;
            --border-subtle:  #181818;
            --text-primary:   #e8e8e8;
            --text-secondary: #cccccc;
            --text-muted:     #666;
            --collapse-hover: #141414;
            --radius-panel:   8px;
            --panel-shadow:   0 2px 8px rgba(0,0,0,0.6);
            --panel-blur:     none;
            --mob-bar-bg:      #080808;
            --mob-bar-border:  #1a1a1a;
            --mob-btn-bg:      #0d0d0d;
            --mob-btn-border:  #222;
            --mob-btn-color:   #888;
            --mob-active-bg:   #003300;
            --mob-active-clr:  #5d5;
            --mob-active-bdr:  #006600;
        }
        body[data-theme="warm"] {
            --bg-body:        #0d0a07;
            --bg-header:      #181108;
            --bg-panel:       #130e08;
            --bg-header-bar:  #181108;
            --bg-input:       #0e0a06;
            --border:         #2e1f0e;
            --border-panel:   #261a0c;
            --border-subtle:  #221608;
            --text-primary:   #d4c4a8;
            --text-secondary: #b8a888;
            --text-muted:     #7a6040;
            --collapse-hover: #1e1508;
            --radius-panel:   8px;
            --panel-shadow:   0 2px 12px rgba(60,30,0,0.3);
            --panel-blur:     none;
            --mob-bar-bg:      #0e0a06;
            --mob-bar-border:  #2e1f0e;
            --mob-btn-bg:      #181108;
            --mob-btn-border:  #3a2010;
            --mob-btn-color:   #8a7050;
            --mob-active-bg:   #2a1800;
            --mob-active-clr:  #c96;
            --mob-active-bdr:  #6a3800;
        }
        body[data-theme="glass"] {
            --bg-body:        #0e1520;
            --bg-header:      rgba(255,255,255,0.03);
            --bg-panel:       rgba(255,255,255,0.04);
            --bg-header-bar:  rgba(255,255,255,0.06);
            --bg-input:       rgba(0,0,0,0.20);
            --border:         rgba(255,255,255,0.10);
            --border-panel:   rgba(255,255,255,0.10);
            --border-subtle:  rgba(255,255,255,0.06);
            --text-primary:   #f0f0f0;
            --text-secondary: #d0d0d0;
            --text-muted:     #999;
            --collapse-hover: rgba(255,255,255,0.06);
            --radius-panel:   16px;
            --panel-shadow:   0 4px 30px rgba(0,0,0,0.15);
            --panel-blur:     blur(6px);
            --mob-bar-bg:      rgba(10,10,20,0.6);
            --mob-bar-border:  rgba(255,255,255,0.12);
            --mob-btn-bg:      rgba(255,255,255,0.07);
            --mob-btn-border:  rgba(255,255,255,0.15);
            --mob-btn-color:   #ddd;
            --mob-active-bg:   rgba(255,255,255,0.07);
            --mob-active-clr:  #fff;
            --mob-active-bdr:  rgba(255,255,255,0.15);
        }
        body[data-theme="glass"] { background: linear-gradient(135deg, #0d1b2a 0%, #1b2a4a 40%, #0f3460 100%) fixed; }

        body { background: var(--bg-body); color: #fff; font-family: monospace; font-size: 13px; }

        /* ---- HEADER BAR ---- */
        .header-bar {
            background: var(--bg-header-bar);
            border-bottom: 1px solid var(--border);
            padding: 8px 16px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            backdrop-filter: var(--panel-blur);
            -webkit-backdrop-filter: var(--panel-blur);
        }
        .header-bar h1 { font-size: 14px; letter-spacing: 2px; color: var(--text-primary); }

        /* ---- MAIN LAYOUT ---- */
        .app-body { display: flex; flex-direction: column; gap: 0; height: calc(100vh - 42px); }


        .stat-row {
            display: flex; justify-content: space-between;
            align-items: center; padding: 3px 0;
            border-bottom: 1px solid #1f1f1f;
        }
        .stat-row:last-child { border-bottom: none; }
        .stat-key   { font-size: 10px; color: #999; }
        .stat-val   { font-size: 12px; color: #eee; text-align: right; }

        .mode-badge {
            display: inline-block; padding: 1px 7px;
            border-radius: 3px; font-weight: bold; font-size: 11px;
        }
        .badge-tgif    { background: #1a3a1a; color: lime; }
        .badge-bm      { background: #1a1a3a; color: cyan; }
        .badge-unknown { background: #2a2a2a; color: #666; }

        .conn-badge { display: inline-block; padding: 1px 7px; border-radius: 3px; font-weight: bold; font-size: 11px; }
        .conn-active   { background: #0a2a0a; color: #4f4; }
        .rx-dot { display:none; }
        /* ---- SECTION ACTIVE HIGHLIGHT ---- */
        .collapse-panel.rx-active {
            background: rgba(4, 25, 184, 0.5);
            border-color: rgba(4, 25, 184, 0.8);
        }
        .collapse-panel.rx-active > .collapse-header { background: transparent; }
        .conn-rx       { background: #0d2a0d; color: lime; box-shadow: 0 0 5px lime; animation: pulse 1s infinite; }
        .collapse-panel.as-rx { transition: background 0.3s, border-color 0.3s; }

        /* ---- UNIFIED RADIO SYSTEMS PANEL ---- */
        .rsys-panel {
            background: var(--bg-panel);
            border: 1px solid var(--border-panel);
            border-radius: var(--radius-panel);
            box-shadow: var(--panel-shadow);
            overflow: hidden;
        }
        .rsys-row {
            display: flex;
            align-items: center;
            border-bottom: 1px solid rgba(255,255,255,0.04);
            min-height: 42px;
            cursor: default;
            transition: background 0.25s;
            position: relative;
        }
        .rsys-row:last-child { border-bottom: none; }
        .rsys-row::before {
            content: '';
            position: absolute;
            left: 0; top: 0; bottom: 0; width: 4px;
            background: transparent;
            transition: background 0.2s, box-shadow 0.2s;
        }
        /* Two-line row variant — grid: content col + buttons col */
        .rsys-row.rsys-2l { display: grid; grid-template-columns: 1fr auto; min-height: unset; }
        .rsys-2l > .rsys-main { grid-column: 1; grid-row: 1; display: flex; align-items: center; min-height: 42px; overflow: hidden; }
        .rsys-2l > .rsys-sub {
            grid-column: 1; grid-row: 2;
            display: flex; align-items: center; flex-wrap: wrap; gap: 5px;
            padding: 3px 10px 5px 70px;
            font-size: 11px; color: #888; min-height: 0;
            position: relative;
        }
        .rsys-2l > .rsys-sub2 {
            grid-column: 1 / 3; grid-row: 3;
            display: flex; align-items: center; flex-wrap: wrap; gap: 5px;
            padding: 3px 10px 5px 70px;
            position: relative;
            font-size: 11px; color: #888; min-height: 0;
        }
        /* Extend col-sep vertical line through sub rows */
        .rsys-2l > .rsys-sub::before,
        .rsys-2l > .rsys-sub2::before {
            content: ''; position: absolute;
            left: 58px; top: 0; bottom: 0;
            width: 1px; background: rgba(255,255,255,0.05);
        }
        /* Buttons column spans both content rows */
        .rsys-2l > .rsys-btns { grid-column: 2; grid-row: 1 / 3; display: flex; align-items: center; padding: 0 6px 0 4px; }
        .rsys-sub-label { font-size: 9px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase; color: #555; flex-shrink: 0; }
        /* Shared row text tokens */
        .rsys-val  { font-size: 13px; font-weight: 700; color: #ddd; white-space: nowrap; flex-shrink: 0; }
        .rsys-val-overflow { overflow: hidden; text-overflow: ellipsis; min-width: 0; flex-shrink: 1; }
        .rsys-meta { font-size: 10px; color: #666; white-space: nowrap; flex-shrink: 0; }
        /* Primary info pill — same style across all protocol rows */
        .rsys-info-pill {
            display: inline-flex; align-items: center; gap: 5px;
            background: #0e1620; border: 1px solid #253550;
            border-radius: 4px; padding: 2px 8px;
            font-size: 12px; font-weight: 700; color: #7ab8e0;
            letter-spacing: 0.3px; white-space: nowrap; flex-shrink: 0;
        }
        .rsys-val-overflow.rsys-info-pill { min-width: 0; flex-shrink: 1; }
        /* Signal bar indicator (SDR sub line) */
        .rsys-sigbars { display:inline-flex; align-items:flex-end; gap:2px; height:16px; flex-shrink:0; margin-right:6px; }
        .rsys-sigbars .sbar { width:6px; border-radius:1px 1px 0 0; background:#252525; transition:background 0.15s; }
        .rsys-sigbars .sbar:nth-child(1) { height:3px;  }
        .rsys-sigbars .sbar:nth-child(2) { height:5px;  }
        .rsys-sigbars .sbar:nth-child(3) { height:7px;  }
        .rsys-sigbars .sbar:nth-child(4) { height:9px;  }
        .rsys-sigbars .sbar:nth-child(5) { height:11px; }
        .rsys-sigbars .sbar:nth-child(6) { height:13px; }
        .rsys-sigbars .sbar:nth-child(7) { height:15px; }
        .rsys-sigbars .sbar:nth-child(8) { height:16px; }
        .rsys-sigbars .sbar.lit         { background:#3cb860; }
        /* Button color helpers */
        .rsys-btn-go   { border-color: #2a4a2a !important; color: #6a9a6a !important; }
        .rsys-btn-warn { border-color: #442222 !important; color: #aa6666 !important; }
        .rsys-ptt-btn {
            align-self: stretch; min-width: 44px; margin-left: 4px; padding: 0 8px;
            background: rgba(200,60,0,0.07); border: 1px solid rgba(200,80,0,0.28);
            border-radius: 4px; color: #c88; font-size: 16px; cursor: pointer;
            display: flex; align-items: center; justify-content: center; user-select: none;
        }
        .rsys-ptt-btn:disabled { opacity: 0.18; cursor: not-allowed; }
        .rsys-ptt-btn.keyed {
            background: #cc2200; color: #fff; border-color: #ff4400;
            box-shadow: 0 0 10px #ff4400; animation: ptt-pulse 0.6s infinite alternate;
        }
        /* left accent bar lights up on activity; no background fill */
        .rsys-row.rx-active::before { background: #3cb860; box-shadow: 0 0 10px rgba(60,200,80,0.7); }
        .rsys-row.tr-active::before { background: #5aabff; box-shadow: 0 0 10px rgba(60,130,255,0.7); }
        .rsys-row.as-rx::before     { background: #3cb860; box-shadow: 0 0 10px rgba(60,200,80,0.7); }
        /* Activity dot — hidden; activity shown via audio dot pill */
        .rsys-act-dot { display: none; }
        /* Audio enabled indicator pill */
        .rsys-audio-dot {
            min-width: 22px; height: 13px; border-radius: 7px;
            background: #1a1200; border: 1px solid #443300;
            flex-shrink: 0;
            display: inline-flex; align-items: center; justify-content: center;
            transition: background 0.2s, border-color 0.2s;
        }
        .rsys-row.audio-on .rsys-audio-dot {
            background: #ffaa00; border-color: #ffaa00;
            box-shadow: 0 0 5px #ffaa00;
        }
        /* Active + audio OFF: outlined pill in section color */
        .rsys-row.rx-active:not(.audio-on) .rsys-audio-dot,
        .rsys-row.as-rx:not(.audio-on)     .rsys-audio-dot {
            background: transparent; border-color: #3cb860;
            animation: txDotPulse 1s ease-in-out infinite;
        }
        .rsys-row.rx-active:not(.audio-on) .rsys-audio-dot::after,
        .rsys-row.as-rx:not(.audio-on)     .rsys-audio-dot::after {
            content: 'RX'; font-size: 8px; font-weight: 800;
            letter-spacing: 0.8px; line-height: 1; color: #3cb860;
        }
        .rsys-row.tr-active:not(.audio-on) .rsys-audio-dot {
            background: transparent; border-color: #5aabff;
            animation: txDotPulse 0.8s ease-in-out infinite;
        }
        .rsys-row.tr-active:not(.audio-on) .rsys-audio-dot::after {
            content: 'RX'; font-size: 8px; font-weight: 800;
            letter-spacing: 0.8px; line-height: 1; color: #5aabff;
        }
        /* Active + audio ON: solid amber pill */
        .rsys-row.audio-on.rx-active .rsys-audio-dot,
        .rsys-row.audio-on.as-rx     .rsys-audio-dot,
        .rsys-row.audio-on.tr-active .rsys-audio-dot {
            background: #ffaa00; border-color: #ffaa00; box-shadow: none;
            animation: txDotPulse 0.9s ease-in-out infinite;
        }
        .rsys-row.audio-on.rx-active .rsys-audio-dot::after,
        .rsys-row.audio-on.as-rx     .rsys-audio-dot::after,
        .rsys-row.audio-on.tr-active .rsys-audio-dot::after {
            content: 'RX'; font-size: 8px; font-weight: 800;
            letter-spacing: 0.8px; line-height: 1; color: #000;
        }
        /* Rows are click targets for audio toggle */
        .rsys-row { cursor: pointer; }
        .rsys-row:hover { background: rgba(255,255,255,0.025); }
        /* Active + audio on: gradient fills exactly the 58px proto column for the full row height */
        .rsys-row.audio-on.rx-active,
        .rsys-row.audio-on.as-rx {
            background: linear-gradient(to right, rgba(20,160,60,0.38) 58px, transparent 58px);
        }
        .rsys-row.audio-on.rx-active:hover,
        .rsys-row.audio-on.as-rx:hover {
            background: linear-gradient(to right, rgba(20,160,60,0.50) 58px, rgba(255,255,255,0.025) 58px);
        }
        .rsys-row.audio-on.tr-active {
            background: linear-gradient(to right, rgba(20,90,220,0.38) 58px, transparent 58px);
        }
        .rsys-row.audio-on.tr-active:hover {
            background: linear-gradient(to right, rgba(20,90,220,0.50) 58px, rgba(255,255,255,0.025) 58px);
        }
        .rsys-btns { cursor: default; }

        .rsys-proto {
            flex-shrink: 0;
            width: 58px;
            padding: 0 8px 0 12px;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 3px;
        }
        .rsys-proto-icon { font-size: 10px; opacity: 0.45; line-height: 1; }
        .rsys-proto-name {
            font-size: 8px; font-weight: 700;
            letter-spacing: 1.5px; text-transform: uppercase;
            color: var(--text-secondary); opacity: 0.7;
            line-height: 1;
            transition: color 0.2s, opacity 0.2s;
        }
        /* Brighten label text when proto column is active */
        .rsys-row.audio-on.rx-active .rsys-proto-name,
        .rsys-row.audio-on.as-rx     .rsys-proto-name { color: #5ee87a; opacity: 1; }
        .rsys-row.audio-on.rx-active .rsys-proto-icon,
        .rsys-row.audio-on.as-rx     .rsys-proto-icon { opacity: 0.8; }
        .rsys-row.audio-on.tr-active .rsys-proto-name { color: #7ac4ff; opacity: 1; }
        .rsys-row.audio-on.tr-active .rsys-proto-icon { opacity: 0.8; }
        .col-sep {
            width: 1px; align-self: stretch;
            background: rgba(255,255,255,0.05); flex-shrink: 0;
        }
        .rsys-tuned {
            flex: 1; min-width: 0;
            display: flex; align-items: center; gap: 6px;
            padding: 0 10px; overflow: hidden;
        }
        .rsys-pills {
            display: flex; align-items: center; gap: 4px;
            padding: 0; flex-shrink: 0;
            max-width: 0; overflow: hidden; opacity: 0;
            transition: max-width 0.25s ease, opacity 0.2s ease, padding 0.25s ease;
        }
        .rsys-row.rx-active .rsys-pills,
        .rsys-row.as-rx    .rsys-pills,
        .rsys-row.tr-active .rsys-pills { max-width: 240px; opacity: 1; padding: 0 6px; }
        .rsys-row.as-connected .rsys-pills { max-width: 240px; opacity: 0.55; padding: 0 6px; }
        .tx-pill {
            display: flex; align-items: center; gap: 4px;
            padding: 2px 7px 2px 5px; border-radius: 10px;
            font-size: 11px; font-weight: 600; white-space: nowrap;
            animation: pillIn 0.2s ease forwards;
        }
        @keyframes pillIn {
            from { transform: scale(0.85); opacity: 0; }
            to   { transform: scale(1);    opacity: 1; }
        }
        .rsys-row.rx-active .tx-pill,
        .rsys-row.as-rx     .tx-pill {
            background: rgba(30,160,80,0.14);
            border: 1px solid rgba(30,200,90,0.35);
            color: #3dd870;
        }
        .rsys-row.tr-active .tx-pill {
            background: rgba(30,90,200,0.15);
            border: 1px solid rgba(60,130,255,0.35);
            color: #5aabff;
        }
        .tx-dot {
            display: inline-block; width: 6px; height: 6px;
            border-radius: 50%; flex-shrink: 0;
        }
        .rsys-row.rx-active .tx-dot,
        .rsys-row.as-rx     .tx-dot { background: #3cb860; box-shadow: 0 0 5px #3cb860; animation: txDotPulse 1s ease-in-out infinite; }
        .rsys-row.tr-active .tx-dot { background: #5aabff; box-shadow: 0 0 5px #5aabff; animation: txDotPulse 0.8s ease-in-out infinite; }
        @keyframes txDotPulse {
            0%,100% { opacity:1; } 50% { opacity:0.3; }
        }
        .tx-pill-detail { font-size: 10px; opacity: 0.7; }
        .rsys-btns {
            display: flex; gap: 3px; padding: 0 8px; flex-shrink: 0;
        }
        .rsys-btn {
            background: transparent;
            border: 1px solid rgba(255,255,255,0.08);
            color: var(--text-secondary);
            border-radius: 4px; padding: 2px 7px;
            font-size: 10px; cursor: pointer; white-space: nowrap;
            line-height: 1.5;
        }
        .rsys-btn:hover { border-color: rgba(255,255,255,0.2); color: var(--text-primary); }
        /* net badges inside rsys rows */
        .rsys-net {
            font-size: 9px; font-weight: 700; letter-spacing: 0.5px;
            padding: 1px 5px; border-radius: 3px; flex-shrink: 0;
            border: 1px solid transparent;
        }
        .rsys-net-bm   { background:#1a3a5a; color:#5ab0f0; border-color:#1a4a80; }
        .rsys-net-tgif { background:#1a2a4a; color:#7090d0; border-color:#1a3060; }
        .rsys-net-p25  { background:#1a2a1a; color:#5ab070; border-color:#1a4a20; }
        .rsys-net-sdr  { background:#1a1a2a; color:#7070c0; border-color:#2a2a50; }
        .rsys-net-c4fm { background:#2a1a2a; color:#c070c0; border-color:#4a1a4a; }
        .rsys-net-on   { background:#0a2a0a; color:#4fd080; border-color:#1a5a20; }
        .rsys-net-off  { background:#1a0a0a; color:#884444; border-color:#3a1a1a; font-style:italic; }
        .rsys-primary {
            font-size: 13px; font-weight: 700;
            color: var(--text-primary); white-space: nowrap; flex-shrink: 0;
        }
        .rsys-label {
            font-size: 12px; color: var(--text-secondary);
            white-space: nowrap; overflow: hidden;
            text-overflow: ellipsis; min-width: 0; flex-shrink: 1;
        }
        .status-strip { display:flex; align-items:center; gap:14px; padding:6px 12px; background:#1a1a1a; flex-wrap:wrap; }
        .strip-label { font-size:9px; color:#888; letter-spacing:1px; text-transform:uppercase; flex-shrink:0; }
        .strip-item { display:flex; align-items:center; gap:4px; font-size:10px; color:#bbb; }
        .conn-idle     { background: #0d1a0d; color: #5c5; }
        .conn-starting { background: #2a2200; color: gold; }
        .conn-offline  { background: #1a1a1a; color: #444; }
        .conn-cached   { background: #1a1a1a; color: #555; font-style: italic; }

        .svc-dot {
            display: inline-block; width: 7px; height: 7px;
            border-radius: 50%; margin-right: 5px;
            background: #333;
        }
        .dot-on   { background: lime; }
        .dot-off  { background: #cc2222; }
        .dot-dim  { background: #444; }
        .dot-warn { background: gold; }

        .svc-text-on   { color: lime; font-size: 11px; }
        .svc-text-off  { color: #cc4444; font-size: 11px; }
        .svc-text-dim  { color: #555; font-size: 11px; }
        .svc-text-warn { color: gold; font-size: 11px; }
        .strip-bw { margin-left: auto; gap: 6px; }
        .bw-arrow { font-size: 8px; opacity: 0.6; }
        .bw-down  { color: #4fc; }
        .bw-up    { color: #f84; }
        #bwRx, #bwTx { font-size: 11px; font-variant-numeric: tabular-nums; min-width: 52px; }

        /* ---- ACTIVE RX INDICATOR (dot only, no background change) ---- */
        .tx-pulse { display: none; }

        /* ---- RIGHT CONTENT ---- */
        .content {
            display: flex;
            flex-direction: column;
            overflow: hidden;
            min-width: 0;
        }

        /* ---- CONTROLS BAR ---- */
        .controls-bar {
            background: #141414;
            border-bottom: 1px solid #222;
            padding: 8px 12px;
            display: flex;
            gap: 6px;
            flex-wrap: wrap;
            align-items: center;
        }

        button {
            padding: 5px 12px; border: none; border-radius: 4px;
            font-family: monospace; font-size: 12px;
            cursor: pointer; letter-spacing: 0.5px;
            background: #2a2a2a; color: #aaa;
        }
        button:hover    { background: #333; color: #fff; }
        button.btn-tgif { background: #1a3a1a; color: lime; }
        button.btn-tgif:hover { background: #234d23; }
        button.btn-bm   { background: #1a1a3a; color: cyan; }
        button.btn-bm:hover { background: #23234d; }
        button.btn-danger { background: #2a1a1a; color: #c66; }
        button.btn-danger:hover { background: #3d2323; }
        button.btn-ptt { background: #1a1a1a; color: #888; border-color: #444; font-weight: bold; letter-spacing: 1px; }
        button.btn-ptt:hover:not(:disabled) { background: #2a1a1a; color: #c66; }
        button.btn-ptt.keyed { background: #cc2200; color: #fff; border-color: #ff4400; box-shadow: 0 0 12px #ff4400; animation: ptt-pulse 0.6s infinite alternate; }
        button.btn-ptt:disabled { opacity: 0.35; cursor: not-allowed; }
        @keyframes ptt-pulse { from { box-shadow: 0 0 8px #ff4400; } to { box-shadow: 0 0 20px #ff6600; } }
        button.btn-tune { background: #2a2a1a; color: gold; }
        button.btn-tune:hover { background: #3d3d23; }
        button.btn-monitor { background: #1a1a1a; color: #777; border-color: #333; }
        button.btn-monitor:hover { background: #222; color: #aaa; }
        button.btn-monitor.active { background: #006600; color: #fff; border-color: #00aa00; font-weight: bold; }
        button.btn-monitor.active.streaming { background: #0055cc; color: #fff; border-color: #0055cc; font-weight: bold; box-shadow: 0 0 10px #0077ff; }
        /* Section-matched idle-active for named monitor buttons */
        #btnMonitor.active                             { background: #002266; color: #7af; border-color: #0055cc; }
        #btnAsAudio.active, #btnAsAudioSidebar.active  { background: #003a18; color: #6f6; border-color: #00aa44; }
        #trAudioToggleOv.active                        { background: #220044; color: #c8f; border-color: #8800cc; }
        #sdrAudioToggleOv.active                       { background: #00303a; color: #4df; border-color: #00aabb; }
        #btnMonitor.active.streaming,
        #btnAsAudio.active.streaming, #btnAsAudioSidebar.active.streaming,
        #trAudioToggleOv.active.streaming,
        #sdrAudioToggleOv.active.streaming             { background: #0055cc; color: #fff; border-color: #0055cc; box-shadow: 0 0 10px #0077ff; }
        button:disabled { opacity: 0.35; cursor: not-allowed; }
        .btn-sidebar-sm {
            font-size: 10px; padding: 2px 7px;
            white-space: nowrap;
            border-radius: 3px; border: 1px solid #444;
            background: #222; color: #aaa;
            cursor: pointer; font-family: monospace;
        }
        .btn-sidebar-sm:hover { background: #333; color: #fff; }
        .btn-sidebar-sm.btn-monitor { background: #1a1a1a; color: #777; border-color: #333; }
        .btn-sidebar-sm.btn-monitor:hover { background: #222; color: #aaa; }
        .btn-sidebar-sm.btn-monitor.active { background: #006600; color: #fff; border-color: #00aa00; font-weight: bold; }
        .btn-sidebar-sm.btn-monitor.active.streaming { background: #0055cc; color: #fff; border-color: #0055cc; font-weight: bold; box-shadow: 0 0 10px #0077ff; }
        #btnMonitor.btn-sidebar-sm.active                  { background: #002266; color: #7af; border-color: #0055cc; }
        #btnAsAudioSidebar.btn-sidebar-sm.active           { background: #003a18; color: #6f6; border-color: #00aa44; }
        #trAudioToggleOv.btn-sidebar-sm.active             { background: #220044; color: #c8f; border-color: #8800cc; }
        #sdrAudioToggleOv.btn-sidebar-sm.active            { background: #00303a; color: #4df; border-color: #00aabb; }
        #btnMonitor.btn-sidebar-sm.active.streaming,
        #btnAsAudioSidebar.btn-sidebar-sm.active.streaming,
        #trAudioToggleOv.btn-sidebar-sm.active.streaming,
        #sdrAudioToggleOv.btn-sidebar-sm.active.streaming  { background: #0055cc; color: #fff; border-color: #0055cc; box-shadow: 0 0 10px #0077ff; }
        .btn-restart-sm {
            font-size: 10px; padding: 2px 7px;
            border-radius: 3px; border: 1px solid #5a2020;
            background: #2a1a1a; color: #e88;
            cursor: pointer; font-family: monospace;
            width: 100%;
        }
        .btn-restart-sm:hover { background: #3d2323; color: #faa; }

        .controls-sep { width: 1px; height: 24px; background: #2a2a2a; margin: 0 2px; }

        .tg-input {
            padding: 5px 8px; background: #222; border: 1px solid #333;
            color: #fff; font-family: monospace; font-size: 12px;
            border-radius: 4px; width: 130px;
        }

        /* ---- PANELS AREA ---- */
        .panels {
            flex: 1;
            overflow: hidden;
            padding: 0;
            display: flex;
            flex-direction: column;
            gap: 0;
        }

        /* ---- DISPATCH LOG ---- */
        .dispatch-log {
            background: #000; border-radius: 4px; padding: 8px;
            height: 160px; overflow-y: auto;
            font-size: 11px; line-height: 1.5;
            border: 1px solid #1a1a1a;
        }
        .log-ok    { color: lime; }
        .log-error { color: tomato; }
        .log-warn  { color: gold; }
        .log-info  { color: #aaa; }

        /* ---- COLLAPSIBLE PANELS ---- */
        .collapse-panel {
            background: var(--bg-panel);
            border-radius: var(--radius-panel);
            overflow: visible;
            border: 1px solid var(--border-panel);
            box-shadow: var(--panel-shadow);
            backdrop-filter: var(--panel-blur);
            -webkit-backdrop-filter: var(--panel-blur);
            transition: background 0.3s, border-color 0.3s;
        }
        .collapse-header {
            display: flex; align-items: center; justify-content: space-between;
            padding: 8px 12px; cursor: pointer; user-select: none;
            background: var(--bg-header);
            border-radius: var(--radius-panel) var(--radius-panel) 0 0;
        }
        .collapse-header:hover { background: var(--collapse-hover); }
        .collapse-header h3 { font-size: 10px; color: var(--text-secondary); letter-spacing: 1px; margin: 0; }
        .collapse-arrow { color: #888; font-size: 12px; transition: transform 0.2s; }
        .collapse-arrow.open { transform: rotate(180deg); }
        .collapse-body { display: none; padding: 10px; }
        .collapse-body.open { display: block; max-height: 60vh; overflow-y: auto; }

        /* ---- LAST HEARD ---- */
        #lastHeardTable { width: 100%; border-collapse: collapse; font-size: 11px; }
        #lastHeardTable th {
            text-align: left; color: #888; padding: 3px 8px;
            border-bottom: 1px solid #2a2a2a;
            font-weight: normal; font-size: 10px; letter-spacing: 1px;
        }
        #lastHeardTable td { padding: 4px 8px; border-bottom: 1px solid #222; }
        #lastHeardTable tr:hover td { background: #1f1f1f; }
        .lh-time     { color: #999; }
        .lh-callsign { color: orange; font-weight: bold; }
        .lh-dmrid    { color: #888; font-size: 10px; }
        .lh-tg       { color: lightgreen; }
        .lh-tgname   { color: #aaa; }
        .lh-tgif     { color: lime; font-size: 10px; }
        .lh-bm       { color: cyan; font-size: 10px; }

        /* ---- VOLUME SLIDER ---- */
        .vol-row {
            display: flex; justify-content: space-between;
            align-items: center; margin-bottom: 6px;
        }
        .vol-label { font-size: 10px; color: #aaa; }
        .vol-pct   { font-size: 11px; color: #ddd; }
        .vol-slider {
            width: 100%; cursor: pointer; outline: none;
            -webkit-appearance: none; appearance: none;
            height: 4px; border-radius: 2px;
            background: linear-gradient(to right, gold 0%, gold var(--vol-pct, 100%), #333 var(--vol-pct, 100%));
        }
        .vol-slider::-webkit-slider-thumb {
            -webkit-appearance: none; appearance: none;
            width: 13px; height: 13px; border-radius: 50%;
            background: gold; cursor: pointer; border: none;
        }
        .vol-slider::-moz-range-thumb {
            width: 13px; height: 13px; border-radius: 50%;
            background: gold; cursor: pointer; border: none;
        }

        .hpf-slider {
            width: 100%; cursor: pointer; outline: none;
            -webkit-appearance: none; appearance: none;
            height: 4px; border-radius: 2px;
            background: linear-gradient(to right, #fa8 0%, #fa8 var(--hpf-pct, 0%), #333 var(--hpf-pct, 0%));
        }
        .hpf-slider::-webkit-slider-thumb {
            -webkit-appearance: none; appearance: none;
            width: 13px; height: 13px; border-radius: 50%;
            background: #fa8; cursor: pointer; border: none;
        }
        .hpf-slider::-moz-range-thumb {
            width: 13px; height: 13px; border-radius: 50%;
            background: #fa8; cursor: pointer; border: none;
        }
        .pres-slider {
            width: 100%; cursor: pointer; outline: none;
            -webkit-appearance: none; appearance: none;
            height: 4px; border-radius: 2px;
            background: linear-gradient(to right, lime 0%, lime var(--pres-pct, 0%), #333 var(--pres-pct, 0%));
        }
        .pres-slider::-webkit-slider-thumb {
            -webkit-appearance: none; appearance: none;
            width: 13px; height: 13px; border-radius: 50%;
            background: lime; cursor: pointer; border: none;
        }
        .pres-slider::-moz-range-thumb {
            width: 13px; height: 13px; border-radius: 50%;
            background: lime; cursor: pointer; border: none;
        }

        /* ---- LOG VIEWER ---- */
        .log-tabs { display: flex; gap: 6px; margin-bottom: 8px; }
        .log-tab {
            padding: 3px 10px; border-radius: 3px; background: #1f1f1f; color: #aaa;
            cursor: pointer; font-size: 11px; border: 1px solid #2a2a2a; font-family: monospace;
        }
        .log-tab:hover { background: #252525; color: #ddd; }
        .log-tab.active { background: #252525; color: #ddd; border-color: #555; }
        .log-tab.tab-mmdvm.active    { border-color: #7af; color: #7af; }
        .log-tab.tab-analog.active   { border-color: lime; color: lime; }
        .log-tab.tab-stfu.active     { border-color: cyan; color: cyan; }
        .log-tab.tab-watchdog.active { border-color: #fa8; color: #fa8; }

        .log-controls { display: flex; gap: 6px; margin-bottom: 6px; align-items: center; }
        .log-controls label { font-size: 10px; color: #aaa; }
        .log-controls input[type=number] {
            width: 50px; padding: 3px 5px; background: #1f1f1f;
            border: 1px solid #333; color: #fff; font-family: monospace;
            font-size: 11px; border-radius: 3px;
        }
        .log-controls button { padding: 3px 8px; font-size: 11px; }
        .btn-autoscroll.on { background: #1a3a1a; color: lime; }

        #logFileContent {
            background: #000; border-radius: 4px; padding: 8px;
            height: 220px; overflow-y: auto;
            font-size: 10px; line-height: 1.5; color: #bbb;
            white-space: pre-wrap; word-break: break-all;
        }
        .log-line-error { color: tomato; }
        .log-line-warn  { color: gold; }
        .log-line-info  { color: #ccc; }
        .log-line-debug { color: #aaa; }
        .log-file-label { font-size: 9px; color: #999; margin-bottom: 4px; }

        /* ---- QUICK TUNE ---- */
        .qt-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 10px;
            margin-bottom: 10px;
        }
        @media (max-width: 480px) {
            .qt-grid { grid-template-columns: 1fr; }
        }
        .qt-section-label {
            font-size: 9px; color: #999;
            letter-spacing: 1px; margin-bottom: 5px;
            text-transform: uppercase;
        }
        .fav-entry {
            display: flex; align-items: stretch;
            gap: 3px; margin-bottom: 3px;
        }
        .btn-fav-tune {
            flex: 1; text-align: left;
            padding: 4px 7px; font-size: 11px;
            overflow: hidden; text-overflow: ellipsis;
            white-space: nowrap; background: #2a2a1a; color: gold;
        }
        .btn-fav-tune:hover { background: #3d3d23; }
        .btn-fav-del {
            background: #1f1515; color: #a06060;
            padding: 4px 7px; font-size: 10px; flex-shrink: 0;
            border: none; border-radius: 4px; cursor: pointer;
            font-family: monospace;
        }
        .btn-fav-del:hover { background: #3d2323; color: #e88; }
        .btn-save-fav { background: #2a2a1a; color: gold; }
        .btn-save-fav:hover { background: #3d3d23; }
        .qt-empty { color: #777; font-size: 10px; padding: 2px 0; }
        .qt-fav-row { display:flex; align-items:center; gap:6px; padding:5px 0; border-bottom:1px solid #2a2a2a; }
        .qt-fav-row:last-child { border-bottom:none; }
        .qt-fav-label { flex:1; font-size:12px; color:#ccc; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
        .btn-danger-sm { background:#3a1010; color:#ff8888; border:1px solid #662222; border-radius:4px; padding:2px 6px; font-size:11px; cursor:pointer; }
        .btn-danger-sm:hover { background:#4a1414; }

        /* TG console grid */
        .tr-console-group { margin-bottom:14px; }
        .tr-console-group-label { font-size:9px; color:#666; letter-spacing:1px; text-transform:uppercase; margin-bottom:5px; }
        .tr-console-buttons { display:flex; flex-wrap:wrap; gap:5px; }
        .tr-tg-btn {
            font-size:10px; padding:5px 9px; border-radius:4px; cursor:pointer;
            border:1px solid #3a5a3a; background:#1a2a1a; color:#88cc88;
            width:160px; text-align:left; transition:background 0.1s;
            display:flex; flex-direction:column; gap:1px; flex-shrink:0;
        }
        .tr-tg-btn:hover { background:#223a22; }
        .tr-tg-btn.disabled { background:#222; border-color:#444; color:#555; }
        .tr-tg-btn.disabled .tr-tg-btn-num { color:#444; }
        .tr-tg-btn.avoided { background:#2a1010; border-color:#662222; color:#cc6666; }
        .tr-tg-btn.avoided .tr-tg-btn-num { color:#882222; }
        .tr-tg-btn.avoided-timed { background:#2a1010; border-color:#662222; color:#cc6666; }
        .tr-tg-btn.avoided-timed .tr-tg-btn-num { color:#882222; }
        @keyframes avoid-flash { 0%,100%{opacity:1;border-color:#662222;} 50%{opacity:0.4;border-color:#cc2222;} }
        .tr-tg-btn.avoided-timed { animation: avoid-flash 1.2s ease-in-out infinite; }
        .tr-tg-btn-name { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; font-weight:bold; }
        .tr-tg-btn-num  { font-size:9px; color:#4a8a4a; font-family:monospace; }

        /* Scanner call log */
        .tr-call-row {
            display:flex; align-items:flex-start; gap:8px; padding:6px 0;
            border-bottom:1px solid #222; cursor:pointer;
        }
        .tr-call-row:last-child { border-bottom:none; }
        .tr-call-row:hover { background:#1f1f1f; border-radius:4px; }
        .tr-call-row.playing { background:#0d1a1f; border-radius:4px; }
        .tr-sys-badge {
            font-size:9px; font-weight:bold; letter-spacing:0.5px; padding:2px 5px;
            border-radius:3px; background:#1a2a3a; color:#4fc3f7; white-space:nowrap;
            margin-top:2px; flex-shrink:0;
        }
        .tr-call-row.emergency .tr-sys-badge { background:#3a1a1a; color:#ff6666; }
        .tr-call-info { flex:1; min-width:0; }
        .tr-tg-name { font-size:12px; color:#ddd; font-weight:bold; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
        .tr-tg-sub  { font-size:10px; color:#777; margin-top:1px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
        .tr-call-meta { font-size:10px; color:#666; text-align:right; white-space:nowrap; flex-shrink:0; }
        .tr-emerg-tag { font-size:9px; color:#ff6666; font-weight:bold; margin-left:4px; }
        .tr-late-tag  { font-size:9px; color:#f0a030; font-weight:bold; margin-left:4px; }
        .qt-hist-net {
            font-size: 9px; color: #999;
            margin-right: 5px; letter-spacing: 0.5px;
        }

        .mobile-action-bar { display: none; }

        /* Audio controls overlay */
        #audioOverlayBtn:hover { background: #2a2a2a; border-color: #888; }

        /* ---- THEME PICKER ---- */
        .theme-btn {
            display: flex; align-items: center; gap: 10px;
            background: #111; border: 1px solid #333; color: #aaa;
            border-radius: 8px; padding: 10px 12px; font-size: 12px;
            cursor: pointer; text-align: left; font-family: monospace;
            transition: border-color 0.15s, background 0.15s;
        }
        .theme-btn:hover { border-color: #666; background: #1a1a1a; }
        .theme-btn.active { border-color: #4fc3f7; color: #4fc3f7; background: #001a2a; }
        .theme-swatch {
            width: 28px; height: 28px; border-radius: 5px; flex-shrink: 0;
            border: 1px solid #444; display: inline-block;
        }
        #audioOverlay {
            display: none; position: fixed; inset: 0; z-index: 50000;
            background: rgba(0,0,0,0.6);
        }
        #audioOverlay.open { display: flex; align-items: center; justify-content: center; }
        #audioOverlayPanel {
            background: #1a1a1a; border: 1px solid #444; border-radius: 10px;
            padding: 16px 20px; width: min(360px, 94vw); max-height: 90vh;
            overflow-y: auto; position: relative;
            box-shadow: 0 8px 32px rgba(0,0,0,0.7);
        }
        #audioOverlayPanel .audio-section { background: #222; border-radius: 7px; padding: 10px 12px; margin-bottom: 10px; }
        #audioOverlayPanel .audio-section:last-child { margin-bottom: 0; }
        #audioOverlayPanel .audio-section-hdr {
            display: flex; align-items: center; gap: 7px;
            font-size: 12px; font-weight: bold; letter-spacing: 1.5px; text-transform: uppercase;
            margin-bottom: 10px; padding-bottom: 6px; border-bottom: 1px solid #333; }
        #audioOverlayPanel .audio-section-hdr .section-icon { font-size: 15px; }
        #audioOverlayPanel .audio-section-hdr.hdr-dmr     { color: #7af; }
        #audioOverlayPanel .audio-section-hdr.hdr-allstar { color: #af7; }
        #audioOverlayPanel .audio-section-hdr.hdr-scanner { color: #fa7; }
        #audioOverlayCloseBtn {
            position: absolute; top: 10px; right: 12px;
            background: none; border: none; color: #888; font-size: 20px; cursor: pointer;
        }
        #audioOverlayCloseBtn:hover { color: #ccc; }

        /* Node connect/disconnect toast */
        #nodeToastContainer {
            position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
            z-index: 100000; display: flex; flex-direction: column;
            align-items: center; gap: 10px; pointer-events: none;
        }
        .node-toast {
            background: #0d2b0d; border: 3px solid #22cc22; color: #88ff88;
            padding: 22px 40px; border-radius: 10px; font-size: clamp(14px, 2.5vw, 22px);
            font-family: monospace; font-weight: bold; letter-spacing: 1px;
            box-shadow: 0 0 40px rgba(0,200,0,0.4), 0 4px 24px rgba(0,0,0,0.8);
            opacity: 1; transition: opacity 0.5s ease;
            text-align: center; min-width: min(300px, 90vw); max-width: 90vw;
            white-space: nowrap;
        }
        .node-toast.disconnect {
            background: #2b0d0d; border-color: #cc2222; color: #ff8888;
            box-shadow: 0 0 40px rgba(200,0,0,0.4), 0 4px 24px rgba(0,0,0,0.8);
        }
        .node-toast.dmr {
            background: #1a1400; border-color: #ccaa00; color: #ffe066;
            box-shadow: 0 0 40px rgba(200,160,0,0.4), 0 4px 24px rgba(0,0,0,0.8);
        }
        .node-toast.fade-out { opacity: 0; }

        @media (max-width: 600px) {
            /* Layout: single column, sidebar hidden */
            /* svh = small viewport height: excludes mobile browser chrome reliably */
            .app-body { height: calc(100svh - 42px); }

            /* Panels fill the screen — flex chain must stay intact so log absorbs space.
               padding-bottom clears the fixed .svc-strip-panel (~45px) so uniVolBar shows above it. */
            .content  { flex: 1; min-height: 0; overflow: hidden; padding-bottom: 50px; }
            .panels   { padding: 0; gap: 0; }

            /* Larger tap targets on collapse headers */
            .collapse-header { min-height: 48px; padding: 0 10px; }
            .collapse-header h3 { font-size: 11px; }

            /* Make key status badges more readable at a glance */
            #connState, #asStateBadge { font-size: 11px !important; padding: 2px 6px; }
            #dmrActiveCall            { font-size: 15px !important; }
            #tgValue                  { font-size: 13px !important; }
            #tgValueName              { font-size: 9px !important; }
            #asNodeBadge              { font-size: 13px !important; }
            #asDirectLinkBadge        { font-size: 12px !important; }
            #modeValue                { font-size: 9px !important; }

            /* Hide non-essential panels entirely on mobile */
            .mobile-hide { display: none !important; }

            /* Dispatch log: shorter on mobile */
            .dispatch-log { height: 100px; }

            /* Modals: full-width, reduced padding, max-height safe zone */
            .modal-panel {
                width: calc(100vw - 16px) !important;
                max-width: calc(100vw - 16px) !important;
                max-height: 88vh !important;
                padding: 10px 10px !important;
                border-radius: 8px !important;
                box-sizing: border-box !important;
                overflow-x: hidden !important;
            }
            /* Ensure nothing inside a modal can widen it */
            .modal-panel * { max-width: 100%; }
            .modal-panel table { font-size: 10px; }
            .modal-panel th, .modal-panel td { padding: 3px 4px !important; }
            .modal-header-row {
                flex-wrap: nowrap !important;
                gap: 4px !important;
            }
            .modal-header-row h3 { font-size: 11px !important; }
            .modal-header-row select { font-size: 10px !important; max-width: 90px; }

            /* Scanner bar: icon-only buttons on mobile */
            .btn-label { display: none !important; }
            #trTgBadge { font-size: 13px !important; }

            /* Log viewer content: scrollable */
            #logFileContent { font-size: 10px; }

            /* Last heard table: horizontal scroll */
            .lh-table-wrap { overflow-x: auto; }

            /* TG console buttons smaller */
            .tr-tg-btn { width: 120px !important; font-size: 9px !important; padding: 4px 6px !important; }

            /* Modals: anchor near top so content isn't hidden behind nav chrome */
            [id$="Modal"] { align-items: flex-start !important; padding-top: 8px; }

            /* Close button always visible and not squeezed */
            .modal-header-row button[onclick*="close"], .modal-header-row button[onclick*="Close"] {
                flex-shrink: 0 !important;
                margin-left: auto !important;
            }

            /* PTT button: full-width easy tap target */
            .btn-ptt { width: 100% !important; font-size: 14px !important; padding: 10px !important; }

            /* Bottom action bar — always visible on mobile */
            .mobile-action-bar {
                display: flex !important;  /* overrides desktop display:none */
                position: fixed;
                bottom: 0; left: 0; right: 0;
                box-sizing: border-box;
                height: 52px;
                background: var(--mob-bar-bg);
                border-top: 1px solid var(--mob-bar-border);
                z-index: 200;
                gap: 4px;
                padding: 5px 5px;
                align-items: stretch;
            }
            .mobile-action-bar .mob-btn {
                flex: 0.7;
                min-width: 0;
                font-size: 10px;
                font-weight: bold;
                text-transform: uppercase;
                border-radius: 5px;
                border: 1px solid var(--mob-btn-border);
                background: var(--mob-btn-bg);
                color: var(--mob-btn-color);
                cursor: pointer;
                display: flex;
                align-items: center;
                justify-content: center;
                overflow: hidden;
                -webkit-tap-highlight-color: transparent;
                padding: 3px 2px;
                transition: background 0.3s, border-color 0.3s, color 0.3s, box-shadow 0.3s;
            }
            /* Active: monitoring enabled, no audio — solid green */
            .mobile-action-bar .mob-btn.active {
                background: #006600;
                color: #aaffaa;
                border-color: #00aa00;
                box-shadow: none;
            }
            /* Streaming: audio flowing — blue matching panel active state */
            .mobile-action-bar .mob-btn.active.streaming {
                background: rgba(4, 25, 184, 0.75);
                color: #c0d8ff;
                border-color: rgba(4, 25, 184, 0.9);
                box-shadow: 0 0 8px rgba(4, 25, 184, 0.6);
            }
            .mobile-action-bar .mob-btn.mob-ptt  { flex: 1.5; font-size: 14px; background: var(--mob-btn-bg); color: var(--mob-btn-color); border-color: var(--mob-btn-border); font-weight: bold; letter-spacing: 1px; }
            .mobile-action-bar .mob-btn.mob-ptt.keyed { background: #cc2200; color: #fff; border-color: #ff4400; box-shadow: 0 0 12px #ff4400; }
            .mobile-action-bar .mob-btn:disabled { opacity: 0.35; }
            /* Services strip: fixed at the bottom */
            .svc-strip-panel {
                position: fixed !important;
                bottom: 0;
                left: 0; right: 0;
                z-index: 199;
                margin: 0 !important;
                border-radius: 0 !important;
                border-left: none !important;
                border-right: none !important;
                border-top: 1px solid #2a2a2a !important;
                box-shadow: none !important;
            }
            .svc-strip-panel .status-strip { gap: 10px; padding: 4px 8px; }
            /* svc-strip-panel no longer used; padding-bottom already 0 above */

            /* Radio rows: main spans full width, buttons drop to sub line */
            .rsys-2l > .rsys-main  { grid-column: 1 / 3; flex-wrap: nowrap; }
            .rsys-2l > .rsys-sub   { grid-column: 1; grid-row: 2; padding-right: 4px; }
            .rsys-2l > .rsys-btns  { grid-column: 2; grid-row: 2; align-self: center; }
            .rsys-2l > .rsys-sub2  { }
            /* Trunk: hide secondary buttons on mobile — still accessible via ☰ modal */
            .tr-mob-hide { display: none !important; }
        }

        /* ---- SOURCE ITEM (hidden — state container only) ---- */
        #activeNowWrap { display: none !important; }
        .rsys-panel { border: none !important; background: transparent !important; padding: 0 !important; margin: 0 !important; }
        .src-item { height: 0 !important; min-height: 0 !important; padding: 0 !important; overflow: hidden !important; border: none !important; display: block !important; }
        .src-info { display: none !important; }
        /* badge colors reused for activity log entries */
        .b-dmr { background:#1a2a1a; color:#3fb950; border-color:#2a4a2a; }
        .b-as  { background:#2a1a1a; color:#ffa657; border-color:#4a2a1a; }
        .b-tr  { background:#1a1a2a; color:#a5b4fc; border-color:#2a2a4a; }
        .b-sdr { background:#0d1a2a; color:#7ec8ff; border-color:#1a3a6a; }
        .b-ysf { background:#2a1a2a; color:#d2a8ff; border-color:#4a2a4a; }

        /* ---- ACTIVITY LOG ---- */
        .act-log-wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; overflow: hidden; background: var(--bg-panel); }
        .act-log-header { display: flex; align-items: center; justify-content: space-between; padding: 9px 14px; border-bottom: 1px solid rgba(255,255,255,0.05); flex-shrink: 0; }
        .act-log-title { font-size: 11px; font-weight: 600; color: #555; letter-spacing: 1.2px; text-transform: uppercase; }
        .act-log-meta { display: flex; align-items: center; gap: 10px; }
        .act-log-live { font-size: 10px; color: #3cb860; display: flex; align-items: center; gap: 4px; }
        .act-log-live::before { content: '●'; }
        .act-log-time { font-size: 11px; color: #444; font-family: monospace; }
        .act-log-entries { flex: 1; overflow: hidden; }
        .log-entry { display: flex; align-items: center; gap: 8px; padding: 5px 14px; border-bottom: 1px solid rgba(255,255,255,0.025); min-height: 0; }
        .log-ts { font-size: 10px; color: #444; font-family: monospace; flex-shrink: 0; min-width: 56px; }
        .log-src { font-size: 9px; font-weight: 700; padding: 2px 0; min-width: 36px; text-align: center; border-radius: 3px; letter-spacing: 0.8px; text-transform: uppercase; flex-shrink: 0; border: 1px solid transparent; }
        .log-text { flex: 1; font-size: 10px; color: #ccc; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .log-extra { font-size: 10px; color: #555; flex-shrink: 0; }
        .log-empty { padding: 24px 14px; font-size: 11px; color: #333; text-align: center; letter-spacing: 0.5px; }

        /* ---- SOURCE STATUS FOOTER ---- */
        .src-footer { display: flex; align-items: stretch; height: 56px; background: var(--bg-panel); border-top: 1px solid rgba(255,255,255,0.06); flex-shrink: 0; overflow: hidden; }
        .sf-item { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px; padding: 0 8px; min-width: 0; overflow: hidden; cursor: pointer; user-select: none; flex: 1; }
        .sf-item:hover .sf-label, .sf-item:hover .sf-state { opacity: 0.75; }
        .sf-item:active { opacity: 0.6; }
        .sf-top { display: flex; align-items: center; gap: 4px; max-width: 100%; }
        .sf-sep { width: 1px; align-self: stretch; margin: 8px 0; background: rgba(255,255,255,0.07); flex-shrink: 0; }
        .sf-dot { width: 6px; height: 6px; border-radius: 50%; background: #2a2a2a; flex-shrink: 0; transition: background 0.3s, box-shadow 0.3s; }
        .sf-item.sf-active .sf-dot { background: #3cb860; box-shadow: 0 0 6px rgba(60,200,80,0.5); }
        .sf-item.sf-idle   .sf-dot { background: #445; }
        .sf-item.sf-scan   .sf-dot { background: #a5b4fc; }
        .sf-item.sf-err    .sf-dot { background: #f88; }
        .sf-label { font-size: 10px; font-weight: 700; color: #555; letter-spacing: 0.5px; text-transform: uppercase; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
        .sf-state { font-size: 10px; color: #444; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; text-align: center; }
        .sf-state-row { display: flex; align-items: center; justify-content: center; gap: 4px; max-width: 100%; }
        .sf-queue-ct { font-size: 9px; font-weight: 700; color: #5aabff; background: rgba(90,171,255,0.12); border: 1px solid rgba(90,171,255,0.3); border-radius: 3px; padding: 0 3px; flex-shrink: 0; white-space: nowrap; }
        .sf-item.sf-active .sf-label, .sf-item.sf-active .sf-state { color: #3cb860; }
        .sf-item.sf-scan   .sf-state { color: #a5b4fc; }
        .sf-item.sf-err    .sf-label, .sf-item.sf-err    .sf-state { color: #f88; }

        /* ---- UNIFIED TOP BAR ---- */
        .uni-topbar {
            display: flex; align-items: center; gap: 10px;
            padding: 0 12px; height: 42px;
            background: var(--bg-header-bar);
            border-bottom: 1px solid var(--border);
            flex-shrink: 0;
        }
        .uni-title {
            font-size: 11px; font-weight: 700; letter-spacing: 2px;
            color: var(--text-primary); text-transform: uppercase; flex-shrink: 0;
        }
        .uni-pills { display: flex; gap: 4px; flex: 1; justify-content: center; min-width: 0; }
        .uni-pill {
            display: flex; align-items: center; justify-content: center; gap: 4px;
            flex: 1; max-width: 54px; min-width: 36px; height: 26px;
            border-radius: 4px; cursor: pointer;
            border: 1px solid rgba(255,255,255,0.07);
            background: rgba(255,255,255,0.03);
            font-size: 10px; font-weight: 600; color: #555;
            letter-spacing: 0.5px; text-transform: uppercase;
            user-select: none;
            transition: background 0.15s, border-color 0.15s, color 0.15s;
        }
        .uni-pill:hover { background: rgba(255,255,255,0.06); border-color: rgba(255,255,255,0.12); color: #888; }
        .uni-pill.p-on { color: #7ec8ff; }
        .uni-pill.p-muted { background: rgba(255,255,255,0.02); border-color: rgba(255,255,255,0.04); color: #3a3a3a; }
        .uni-pill.p-rx { background: #0d1a2a; border-color: #2a4a7f; color: #7ec8ff; }
        .uni-pill .u-dot { width: 5px; height: 5px; border-radius: 50%; background: #333; flex-shrink: 0; transition: background 0.2s; }
        .uni-pill.p-on .u-dot { background: #3fb950; box-shadow: 0 0 4px #3fb950; }
        .uni-pill.p-rx .u-dot { background: #3fb950; box-shadow: 0 0 6px #3fb950; animation: txDotPulse 0.8s ease-in-out infinite; }
        .uni-topbar-right { display: flex; align-items: center; gap: 5px; flex-shrink: 0; }
        @media (max-width: 540px) {
            .uni-title { display: none; }
            .uni-pill { font-size: 9px; gap: 3px; }
            .uni-topbar { gap: 6px; padding: 0 8px; }
        }
        .uni-icon-btn {
            width: 26px; height: 26px; border-radius: 4px; padding: 0;
            background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.07);
            color: #777; font-size: 13px; cursor: pointer;
            display: flex; align-items: center; justify-content: center;
            font-family: inherit;
        }
        .uni-icon-btn:hover { background: rgba(255,255,255,0.08); color: #bbb; }

        /* ---- ACTIVE NOW ---- */
        .active-now-wrap {
            display: none; padding: 8px 10px 6px;
            border-bottom: 1px solid rgba(255,255,255,0.04);
            background: var(--bg-panel);
        }
        .active-now-wrap.has-cards { display: block; }
        .an-label {
            font-size: 9px; font-weight: 700; letter-spacing: 1.4px;
            color: #444; text-transform: uppercase; margin-bottom: 6px;
        }
        .an-cards { display: flex; flex-direction: column; gap: 5px; }
        .an-card {
            display: flex; align-items: center; gap: 9px;
            background: rgba(255,255,255,0.025);
            border: 1px solid rgba(255,255,255,0.07);
            border-radius: 6px; padding: 7px 10px;
            animation: pillIn 0.2s ease forwards;
        }
        .an-card.an-dmr { border-color: rgba(60,200,80,0.2); }
        .an-card.an-tr  { border-color: rgba(90,170,255,0.2); }
        .an-card.an-as  { border-color: rgba(255,165,80,0.2); }
        .an-card.an-sdr { border-color: rgba(126,200,255,0.2); }
        .an-card.an-ysf { border-color: rgba(210,168,255,0.2); }
        .an-badge {
            font-size: 9px; font-weight: 700;
            padding: 2px 0; width: 36px; text-align: center;
            border-radius: 3px; letter-spacing: 0.8px; text-transform: uppercase; flex-shrink: 0;
            border: 1px solid transparent;
        }
        .an-badge.b-dmr { background:#1a2a1a; color:#3fb950; border-color:#2a4a2a; }
        .an-badge.b-tr  { background:#1a1a2a; color:#5aabff; border-color:#2a2a4a; }
        .an-badge.b-as  { background:#2a1a1a; color:#ffa657; border-color:#4a2a1a; }
        .an-badge.b-sdr { background:#0d1a2a; color:#7ec8ff; border-color:#1a3a6a; }
        .an-badge.b-ysf { background:#2a1a2a; color:#d2a8ff; border-color:#4a2a4a; }
        .an-info { flex: 1; min-width: 0; }
        .an-main { font-size: 13px; font-weight: 500; color: #ddd; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .an-sub  { font-size: 10px; color: #666; margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .an-dur  { font-size: 11px; color: #3fb950; font-variant-numeric: tabular-nums; flex-shrink: 0; }
        .an-dur.an-tr { color: #5aabff; }

        /* ---- BOTTOM VOL BAR ---- */
        .uni-vol-bar {
            display: flex; align-items: center; gap: 8px;
            padding: 7px 12px; flex-shrink: 0;
            border-top: 1px solid rgba(255,255,255,0.05);
            background: var(--bg-header-bar);
        }
        .uni-vol-src {
            font-size: 9px; font-weight: 700; letter-spacing: 0.5px;
            text-transform: uppercase; flex-shrink: 0;
            padding: 2px 6px; border-radius: 3px; border: 1px solid;
            text-align: center; transition: background 0.2s, color 0.2s, border-color 0.2s;
        }
        .uni-vol-slider { flex: 1; height: 3px; accent-color: #388bfd; cursor: pointer; }
        .uni-vol-pct {
            font-size: 11px; color: #666;
            min-width: 32px; text-align: right; font-variant-numeric: tabular-nums; flex-shrink: 0;
        }
    </style>
</head>
<body>

    <div class="uni-topbar">
        <span class="uni-title">Dispatch</span>
        <div class="uni-pills">
            <div class="uni-pill" id="pill-dmr" onclick="pillToggle('dmr')" title="DMR — click to mute/unmute"><span class="u-dot"></span>DMR</div>
            <div class="uni-pill" id="pill-as"  onclick="pillToggle('as')"  title="AllStar — click to mute/unmute"><span class="u-dot"></span>AS</div>
            <div class="uni-pill" id="pill-tr"  onclick="pillToggle('tr')"  title="Trunk — click to mute/unmute"><span class="u-dot"></span>Trunk</div>
            <div class="uni-pill" id="pill-sdr" onclick="pillToggle('sdr')" title="SDR — click to mute/unmute"><span class="u-dot"></span>SDR</div>
            <div class="uni-pill" id="pill-ysf" onclick="pillToggle('ysf')" title="YSF — click to mute/unmute"><span class="u-dot"></span>YSF</div>
        </div>
        <div class="uni-topbar-right">
            <button id="audioOverlayBtn" onclick="toggleAudioOverlay()" class="uni-icon-btn" title="Audio controls">&#127911;</button>
            <button onclick="openSettingsModal()" class="uni-icon-btn" title="Settings">&#9881;</button>
            <button id="wakeLockBtn" onclick="toggleWakeLock()" class="uni-icon-btn" title="Keep screen awake" style="display:none;">&#9728;</button>
        </div>
    </div>

    <div class="app-body" id="appBody">

    <!-- MOBILE BOTTOM ACTION BAR (must be before <script> so getElementById works at parse time) -->
    <div id="nodeToastContainer"></div>


    <div id="audioOverlay" onclick="closeAudioOverlayIfBackdrop(event)">
        <div id="audioOverlayPanel">
            <button id="audioOverlayCloseBtn" onclick="toggleAudioOverlay()">&#10005;</button>

            <div class="audio-section">
                <div class="audio-section-hdr hdr-dmr">
                    <span class="section-icon">📻</span> DMR Audio
                </div>
                <div class="vol-row">
                    <span class="vol-label">Volume</span>
                    <button id="dmrMuteBtn" onclick="toggleMuteDmr()" class="btn-sidebar-sm">Mute</button>
                    <button id="btnMonitor" onclick="toggleMonitor(this)" class="btn-sidebar-sm btn-monitor">&#128264; Monitor</button>
                    <span class="vol-pct" id="volDisplay">100%</span>
                </div>
                <input type="range" class="vol-slider" id="volSlider" min="0" max="100" value="100"
                       oninput="setVolume(this.value)">
                <div class="vol-row" style="margin-top:8px;">
                    <span class="vol-label">High Pass</span>
                    <span class="vol-pct" id="hpfDisplay" style="color:#fa8;">OFF</span>
                </div>
                <input type="range" class="hpf-slider" id="hpfSlider" min="100" max="600" step="10" value="220"
                       oninput="setHpFilter(this.value)">
                <div class="vol-row" style="margin-top:8px;">
                    <span class="vol-label">Presence</span>
                    <span class="vol-pct" id="presDisplay" style="color:lime;">0 dB</span>
                </div>
                <input type="range" class="pres-slider" id="presSlider" min="0" max="12" step="0.5" value="0"
                       oninput="setPresence(this.value)">
                <div class="vol-row" style="margin-top:8px;">
                    <span class="vol-label">Noise Gate</span>
                    <label style="cursor:pointer; color:#ddd; font-size:11px;">
                        <input type="checkbox" id="gateToggle" onchange="setGate(this.checked)"> Enable
                    </label>
                </div>
                <div id="audioStats" style="font-size:10px;color:#999;margin-top:8px;">Buffer: -- | Underruns: --</div>
            </div>

            <div class="audio-section">
                <div class="audio-section-hdr hdr-allstar">
                    <span class="section-icon">⚡</span> Allstar Audio
                </div>
                <div class="vol-row">
                    <span class="vol-label">Volume</span>
                    <button id="asMuteBtn" onclick="toggleMuteAllstar()" class="btn-sidebar-sm">Mute</button>
                    <button id="btnAsAudioSidebar" onclick="toggleAllstarAudio(this)" class="btn-sidebar-sm btn-monitor">&#128264; Monitor</button>
                    <span class="vol-pct" id="asVolDisplay">100%</span>
                </div>
                <input type="range" class="vol-slider" id="asVolSlider" min="0" max="100" value="100"
                       oninput="setAllstarVolume(this.value)">
                <div style="margin-top:8px;">
                    <button class="btn-ptt" id="btnPTTOv" disabled
                            style="width:100%;font-size:11px;">&#127908; PTT — Hold to Talk</button>
                </div>
                <div style="margin-top:6px;display:flex;align-items:center;gap:6px;">
                    <span class="vol-label" style="flex-shrink:0;">Mic Level</span>
                    <div style="flex:1;height:8px;background:#111;border:1px solid #333;border-radius:4px;overflow:hidden;">
                        <div id="micMeterBar" style="height:100%;width:0%;background:#00cc44;border-radius:4px;transition:width 0.05s;"></div>
                    </div>
                    <button id="btnMicTest" class="btn-sidebar-sm" style="flex-shrink:0;font-size:10px;padding:2px 5px;" onclick="testMic()">Test</button>
                </div>
            </div>

            <div class="audio-section">
                <div class="audio-section-hdr hdr-scanner">
                    <span class="section-icon">📡</span> Trunk RX Audio
                </div>
                <div class="vol-row">
                    <span class="vol-label">Volume</span>
                    <button id="trAudioToggleOv" onclick="trToggleAudio()" class="btn-sidebar-sm btn-monitor">&#128264; Enable</button>
                    <button id="trNormBtnOv" onclick="trToggleNorm()"
                            title="Level normalize OFF — click to enable"
                            style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;padding:1px 6px;font-size:10px;cursor:pointer;white-space:nowrap;">
                        Norm
                    </button>
                    <button id="trFilterBtnOv" onclick="trToggleFilter()"
                            title="Voice filter OFF — click to enable"
                            style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;padding:1px 6px;font-size:10px;cursor:pointer;white-space:nowrap;">
                        Filter
                    </button>
                    <span class="vol-pct" id="trVolDisplayOv">100%</span>
                </div>
                <input type="range" class="vol-slider" id="trVolSliderOv" min="0" max="100" value="100"
                       oninput="setTrVolumeOv(this.value)">
            </div>

            <div class="audio-section">
                <div class="audio-section-hdr" style="color:#7df;">
                    <span class="section-icon">📡</span> SDR Scanner Audio
                </div>
                <div class="vol-row">
                    <span class="vol-label">Volume</span>
                    <button id="sdrAudioToggleOv" onclick="sdrToggleAudio()" class="btn-sidebar-sm btn-monitor">&#128264; Enable</button>
                    <span class="vol-pct" id="sdrVolDisplayOv">100%</span>
                </div>
                <input type="range" class="vol-slider" id="sdrVolSliderOv" min="0" max="100" value="100"
                       oninput="sdrSetVolume(this.value)">
                <div class="vol-row" style="margin-top:6px;">
                    <span class="vol-label">LP Cut</span>
                    <span class="vol-pct" id="sdrLpDisplay">3.0 kHz</span>
                </div>
                <input type="range" class="vol-slider" id="sdrLpSliderOv" min="500" max="8000" step="100" value="3000"
                       oninput="sdrSetLp(this.value)">
                <div class="vol-row" style="margin-top:6px;">
                    <span class="vol-label">HP Cut</span>
                    <span class="vol-pct" id="sdrHpDisplay">Off</span>
                </div>
                <input type="range" class="vol-slider" id="sdrHpSliderOv" min="0" max="600" step="10" value="0"
                       oninput="sdrSetHp(this.value)">
            </div>

            <div class="audio-section">
                <div class="audio-section-hdr" style="color:#c8f;">
                    <span class="section-icon">📻</span> YSF Reflector Audio
                </div>
                <div class="vol-row">
                    <span class="vol-label">Volume</span>
                    <button id="ysfAudioToggleOv" onclick="ysfToggleAudio()" class="btn-sidebar-sm btn-monitor">&#128264; Enable</button>
                    <span class="vol-pct" id="ysfVolDisplayOv">100%</span>
                </div>
                <input type="range" class="vol-slider" id="ysfVolSliderOv" min="0" max="100" value="100"
                       oninput="ysfSetVolume(this.value)">
                <div id="ysfStatusRow" style="margin-top:6px;font-size:11px;color:#888;">—</div>
            </div>
        </div>
    </div>


        <!-- MAIN CONTENT -->
        <div class="content">


            <!-- PANELS -->
            <div class="panels">


                <!-- ACTIVITY LOG -->
                <div class="act-log-wrap">
                    <div class="act-log-header">
                        <span class="act-log-title">Activity Log</span>
                        <div class="act-log-meta">
                            <span class="act-log-live">Live</span>
                            <span id="actLogTime" class="act-log-time">--:--:--</span>
                        </div>
                    </div>
                    <div id="actLogEntries" class="act-log-entries">
                        <div class="log-empty">Waiting for activity…</div>
                    </div>
                </div>

                <!-- SOURCE STATUS FOOTER -->
                <div class="src-footer">
                    <div class="sf-item" id="sf-dmr" onclick="openDmrModal()"><div class="sf-top"><span class="sf-dot"></span><span class="sf-label">DMR</span></div><span class="sf-state" id="sf-dmr-state">Idle</span></div>
                    <div class="sf-sep"></div>
                    <div class="sf-item" id="sf-as" onclick="openAsModal()"><div class="sf-top"><span class="sf-dot"></span><span class="sf-label">AS</span></div><span class="sf-state" id="sf-as-state">Idle</span></div>
                    <div class="sf-sep"></div>
                    <div class="sf-item" id="sf-tr" onclick="openTrModal()"><div class="sf-top"><span class="sf-dot"></span><span class="sf-label">Trunk</span></div><div class="sf-state-row"><span class="sf-state" id="sf-tr-state">Idle</span><span id="trQueueCountFt" class="sf-queue-ct" style="display:none"></span></div></div>
                    <div class="sf-sep"></div>
                    <div class="sf-item" id="sf-sdr" onclick="openSdrModal()"><div class="sf-top"><span class="sf-dot"></span><span class="sf-label">SDR</span></div><span class="sf-state" id="sf-sdr-state">Offline</span></div>
                    <div class="sf-sep"></div>
                    <div class="sf-item" id="sf-ysf" onclick="openYsfModal()"><div class="sf-top"><span class="sf-dot"></span><span class="sf-label">YSF</span></div><span class="sf-state" id="sf-ysf-state">Idle</span></div>
                </div>

                <!-- ACTIVE NOW -->
                <div id="activeNowWrap" class="active-now-wrap">
                    <div class="an-label">Active now</div>
                    <div id="an-cards" class="an-cards"></div>
                </div>

                <!-- UNIFIED RADIO SYSTEMS PANEL -->
                <div class="rsys-panel">

                <!-- DMR -->
                <div class="rsys-row src-item" id="dmrSection" onclick="toggleMonitor()">
                    <span class="src-badge b-dmr">DMR</span>
                    <span class="rsys-audio-dot" title="Audio"></span>
                    <div class="src-info">
                        <span class="mode-badge badge-unknown" id="modeValue">--</span>
                        <span id="tgValue"></span>
                        <span id="tgValueName" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:160px;"></span>
                        <span id="dmrActiveCall" style="font-weight:bold;letter-spacing:1px;color:#4f4;"></span>
                    </div>
                    <span id="dmrActualBadge" style="display:none;font-size:9px;font-weight:bold;background:#2a1000;border:1px solid #884400;color:#faa;border-radius:3px;padding:1px 5px;letter-spacing:0.5px;white-space:nowrap;"></span>
                    <div id="dmrInfoPill" style="display:none;"></div>
                </div>

                <!-- DMR MODAL -->
                <div id="dmrModal" onclick="closeDmrModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(480px,94vw);max-height:90vh;
                                overflow-y:auto;position:relative;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:12px;gap:10px;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128251; DMR CONTROLS</h3>
                            <span id="txCallsign" style="color:lime;font-weight:bold;font-size:16px;letter-spacing:2px;margin-left:4px;">STANDBY</span>
                            <button onclick="closeDmrModal()"
                                    style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
                        </div>
                        <div style="color:#bbb;font-size:12px;margin-bottom:4px;"><span id="txDetail">&mdash;</span></div>
                        <div style="color:#999;font-size:10px;margin-bottom:10px;">
                            <span id="tgName"></span>
                            &nbsp;Since <span id="connectedSince">--</span>
                            &nbsp;<span id="txTime">&nbsp;</span>
                        </div>
                        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding-top:8px;border-top:1px solid #2a2a2a;margin-top:4px;">
                            <button class="btn-tgif" id="btnTGIF" onclick="action('/api/tgif', 'Switching to TGIF...')">&#9654; TGIF</button>
                            <button class="btn-bm"   id="btnBM"   onclick="action('/api/bm',   'Switching to BrandMeister...')">&#9654; BM</button>
                            <div class="controls-sep"></div>
                            <input class="tg-input" type="text" id="tgInput" placeholder="Talkgroup...">
                            <button class="btn-tune"     onclick="tuneTG()">&#9654; Tune</button>
                            <button class="btn-save-fav" onclick="saveFavorite()" title="Save to favorites for current network">&#9733; Fav</button>
                        </div>
                        <div id="tuneStatus" style="font-size:10px;min-height:14px;padding-top:3px;color:#aaa;"></div>
                        <!-- Favorites -->
                        <div style="margin-top:10px;padding-top:10px;border-top:1px solid #2a2a2a;">
                            <div class="qt-section-label" style="margin-bottom:6px;">FAVORITES</div>
                            <div id="dmrFavList" style="display:flex;flex-wrap:wrap;gap:5px;"></div>
                        </div>
                    </div>
                </div>

                <!-- ALLSTAR -->
                <div class="rsys-row src-item" id="asSidebarSection" onclick="toggleAllstarAudio()">
                    <span class="src-badge b-as">AS</span>
                    <span class="rsys-audio-dot" title="Audio"></span>
                    <div class="src-info">
                        <span class="conn-badge conn-offline" id="asStateBadge" style="display:none;"></span>
                        <span id="asDirectLinkBadge" class="rsys-info-pill" style="display:none;"><span id="asDirectLinkNode"></span></span>
                        <span id="asNodeBadge" style="font-weight:bold;letter-spacing:0.3px;"></span>
                    </div>
                    <span id="asNodeListBar" style="display:none;">--</span>
                    <button id="mobBtnPTT" class="rsys-ptt-btn" disabled title="PTT — Hold to Talk" style="display:none;"></button>
                </div>

                <!-- ALLSTAR CONTROLS MODAL -->
                <div id="asModal" onclick="closeAsModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(480px,94vw);
                                max-height:85vh;display:flex;flex-direction:column;
                                position:relative;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:12px;flex-shrink:0;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#9889; ALLSTAR CONTROLS</h3>
                            <button onclick="openAsQuickTuneModal()"
                                    style="margin-left:auto;background:#222;border:1px solid #444;color:#ffa657;border-radius:4px;
                                           padding:2px 9px;font-size:11px;cursor:pointer;white-space:nowrap;">&#9733; Favorites</button>
                            <button onclick="closeAsModal()"
                                    style="margin-left:8px;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
                        </div>
                        <div style="overflow-y:auto;flex:1;min-height:0;">
                            <div style="display:flex;gap:6px;margin-bottom:10px;align-items:center;flex-wrap:wrap;">
                                <button class="btn-monitor" id="btnAsConnect"   onclick="allstarConnect()">&#9654; Connect</button>
                                <button class="btn-danger"  id="btnAsDisconnect" onclick="allstarDisconnect()" disabled>&#9632; Disconnect</button>
                                <button class="btn-monitor" id="btnAsAudio"     onclick="toggleAllstarAudio(this)">&#128264; Audio</button>
                            </div>
                            <div style="margin-bottom:10px;">
                                <div class="qt-section-label" style="margin-bottom:5px;">TRANSMIT</div>
                                <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
                                    <select id="micDeviceSelect" style="flex:1;min-width:120px;background:#1a1a1a;color:#ccc;border:1px solid #333;border-radius:4px;font-size:11px;padding:3px 5px;" onchange="onMicDeviceChange()">
                                        <option value="">-- select mic --</option>
                                    </select>
                                    <button class="btn-ptt" id="btnPTT" disabled>&#127908; PTT — Hold to Talk</button>
                                </div>
                            </div>
                            <div style="margin-bottom:10px;">
                                <div class="qt-section-label" style="margin-bottom:5px;">NODE LINKING</div>
                                <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                                    <input class="tg-input" type="text" id="asRemoteNode"
                                           placeholder="Remote node #..." style="width:140px;">
                                    <button class="btn-tune"   onclick="allstarLink('monitor')">&#9654; Monitor</button>
                                    <button class="btn-tune"   onclick="allstarLink('transceive')">&#9654; Xceive</button>
                                    <button class="btn-danger" onclick="allstarUnlink()">&#9632; Unlink</button>
                                </div>
                            </div>
                            <div style="margin-bottom:10px;">
                                <div class="qt-section-label" style="margin-bottom:5px;">COMMAND</div>
                                <div style="display:flex;gap:6px;align-items:center;">
                                    <input class="tg-input" type="text" id="asCommand"
                                           placeholder="e.g. *70" style="width:120px;"
                                           onkeydown="if(event.key==='Enter') allstarCommand()">
                                    <button class="btn-tune" onclick="allstarCommand()">&#9654; Send</button>
                                    <button class="btn-tune" onclick="allstarSendCmd('*70')" title="Node status">&#9432; Status</button>
                                </div>
                            </div>
                            <div style="margin-bottom:10px;">
                                <div class="qt-section-label" style="margin-bottom:5px;">CONNECTED NODES</div>
                                <div id="asNodeList" style="font-size:12px;color:#ddd;min-height:16px;">--</div>
                            </div>
                            <div style="margin-top:8px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                                <label style="font-size:11px;color:#888;white-space:nowrap;">Node alert duration (s)</label>
                                <input type="number" id="nodeToastDurationInput" min="2" max="60" value="10"
                                    style="width:54px;background:#111;border:1px solid #444;color:#ccc;
                                           border-radius:4px;padding:2px 5px;font-size:12px;"
                                    onchange="setNodeToastDuration(this.value)">
                                <label style="font-size:11px;color:#888;white-space:nowrap;display:flex;align-items:center;gap:4px;cursor:pointer;">
                                    <input type="checkbox" id="nodeAlertSoundChk" onchange="setNodeAlertSound(this.checked)">
                                    Alert sound
                                </label>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- ALLSTAR QUICK TUNE MODAL -->
                <div id="asQuickTuneModal" onclick="closeAsQuickTuneModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(400px,94vw);
                                max-height:85vh;display:flex;flex-direction:column;
                                position:relative;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:12px;flex-shrink:0;position:sticky;top:0;background:#1a1a1a;z-index:1;padding-bottom:8px;border-bottom:1px solid #333;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#9733; ALLSTAR FAVORITES</h3>
                            <button onclick="closeAsQuickTuneModal()"
                                    style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
                        </div>
                        <div style="display:flex;gap:6px;align-items:center;margin-bottom:10px;flex-shrink:0;">
                            <input class="tg-input" type="text" id="asNodeFavInput" placeholder="Node #..." style="width:110px;">
                            <input class="tg-input" type="text" id="asNodeFavLabel" placeholder="Label (optional)" style="flex:1;">
                            <button class="btn-save-fav" onclick="saveAsFavorite()" title="Save to favorites">&#9733; Save</button>
                        </div>
                        <div style="overflow-y:auto;flex:1;min-height:0;">
                            <div class="qt-section-label" style="margin-bottom:6px;">Saved Nodes</div>
                            <div id="asFavList"><div class="qt-empty">None saved</div></div>
                        </div>
                    </div>
                </div>

                <!-- TRUNK RX -->
                <div class="rsys-row src-item" id="trSection" onclick="trToggleAudio()">
                    <span class="src-badge b-tr">Trunk</span>
                    <span class="rsys-audio-dot" title="Audio"></span>
                    <div class="src-info">
                        <span id="trTgBadge" class="rsys-info-pill rsys-val-overflow">--</span>
                        <span id="trSystemBadge" class="rsys-meta" style="font-size:10px;color:#666;">--</span>
                    </div>
                    <!-- Hidden IDs preserved for JS -->
                    <span id="trErrBadge" style="display:none;"></span>
                    <span id="trAvoidTimer" style="display:none;"></span>
                    <span id="trLockedBadge" style="display:none;"></span>
                    <span id="trLockedTgBadge" style="display:none;"></span>
                    <span id="trPausedBadge" style="display:none;">PAUSED</span>
                    <span id="trQueueCount" class="sf-queue-ct" style="display:none;"></span>
                    <span id="trSkippedBadge" style="display:none;">SKIPPED</span>
                    <span id="trAvoidBtnLabel" style="display:none;"></span>
                    <button id="trPauseBtn" onclick="trPauseToggle()" style="display:none;">⏸</button>
                    <button id="trAvoidBtn" onclick="trAvoid()" style="display:none;">⛔</button>
                    <button id="trLockSysBtnRow" onclick="trLockSysToggle()" style="display:none;">📡</button>
                    <button id="trLockTgBtnRow" onclick="trLockTgToggle()" style="display:none;">#</button>
                </div>
                <!-- trTimeBadge kept in DOM for JS compatibility (not shown in bar) -->
                <span id="trTimeBadge" style="display:none;"></span>

                <!-- SDR -->
                <div class="rsys-row src-item" id="sdrSection" onclick="sdrToggleAudio()">
                    <span class="src-badge b-sdr">SDR</span>
                    <span class="rsys-audio-dot" title="Audio"></span>
                    <div class="src-info">
                        <span id="sdrOfflineBadge" style="font-size:9px;font-weight:bold;background:#2a0000;border:1px solid #660000;color:#f88;border-radius:3px;padding:1px 5px;letter-spacing:0.5px;flex-shrink:0;">OFFLINE</span>
                        <span id="sdrFreqBadge" class="rsys-info-pill">--</span>
                        <span id="sdrLabelBadge" class="rsys-meta" style="font-size:10px;color:#666;"></span>
                    </div>
                    <!-- Hidden IDs preserved for JS -->
                    <span id="sdrHoldBadge" style="display:none;font-size:9px;font-weight:bold;background:#003a00;border:1px solid #00aa00;color:#4f4;border-radius:3px;padding:1px 5px;letter-spacing:0.5px;">HOLD</span>
                    <span id="sdrSignalBars" class="rsys-sigbars" style="display:none;"><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span><span class="sbar"></span></span>
                    <span id="sdrLagBadge" style="display:none;"></span>
                    <button id="sdrSkipBtn" onclick="sdrBarSkipToggle()" style="display:none;">⊘</button>
                    <button id="sdrHoldBtn" onclick="sdrHoldToggle()" style="display:none;">🔒</button>
                    <button id="sdrBarEditBtn" onclick="sdrBarEditCurrent()" style="display:none;">✎</button>
                </div>

                <!-- SDR CHANNEL MODAL -->
                <div id="sdrModal" onclick="closeSdrModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(560px,96vw);max-height:90vh;
                                display:flex;flex-direction:column;position:relative;
                                box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <!-- Header row -->
                        <div style="display:flex;align-items:center;margin-bottom:10px;flex-shrink:0;gap:8px;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">📡 SDR CHANNELS</h3>
                            <button onclick="sdrShowAddForm()"
                                    style="margin-left:auto;background:#1a2a1a;border:1px solid #3a6a3a;color:#4f4;
                                           border-radius:4px;padding:2px 10px;font-size:11px;cursor:pointer;">+ Add</button>
                            <button onclick="closeSdrModal()"
                                    style="background:none;border:none;color:#888;font-size:20px;cursor:pointer;">✕</button>
                        </div>
                        <!-- Active channel controls -->
                        <div id="sdrModalCurrent" style="display:flex;align-items:center;gap:10px;
                             padding:8px 10px;background:#111;border-radius:6px;margin-bottom:10px;flex-shrink:0;">
                            <div style="flex:1;min-width:0;">
                                <div style="font-size:9px;color:#556;letter-spacing:1px;text-transform:uppercase;margin-bottom:3px;">Active Channel</div>
                                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                                    <span id="sdrModalFreq" style="font-size:13px;font-weight:bold;color:#7ec8ff;font-family:monospace;">--</span>
                                    <span id="sdrModalLabel" style="font-size:11px;color:#888;"></span>
                                    <span id="sdrModalHoldBadge" style="display:none;font-size:9px;font-weight:bold;
                                          background:#003a00;border:1px solid #00aa00;color:#4f4;
                                          border-radius:3px;padding:1px 5px;letter-spacing:0.5px;">HOLD</span>
                                </div>
                            </div>
                            <div style="display:flex;gap:6px;flex-shrink:0;">
                                <button id="sdrModalSkipBtn" onclick="sdrBarSkipToggle()"
                                        style="background:#1a1a1a;border:1px solid #444;color:#aaa;
                                               border-radius:4px;padding:4px 10px;font-size:11px;cursor:pointer;">⊘ Skip</button>
                                <button id="sdrModalHoldBtn" onclick="sdrHoldToggle()"
                                        style="background:#1a1a1a;border:1px solid #444;color:#aaa;
                                               border-radius:4px;padding:4px 10px;font-size:11px;cursor:pointer;">🔒 Hold</button>
                                <button id="sdrModalEditBtn" onclick="sdrBarEditCurrent()"
                                        style="background:#1a1a1a;border:1px solid #444;color:#aaa;
                                               border-radius:4px;padding:4px 10px;font-size:11px;cursor:pointer;">✎ Edit</button>
                            </div>
                        </div>
                        <!-- Bank toggles (populated by JS) -->
                        <div id="sdrBankPanel" style="display:none;margin-bottom:8px;flex-shrink:0;">
                            <div style="font-size:9px;color:#556;letter-spacing:1.2px;text-transform:uppercase;margin-bottom:4px;">Scan Banks</div>
                            <div id="sdrBankBtns" style="display:flex;flex-wrap:wrap;gap:4px;"></div>
                        </div>
                        <!-- Add channel form (hidden by default) -->
                        <div id="sdrAddForm" style="display:none;background:#222;border-radius:6px;padding:10px;margin-bottom:10px;flex-shrink:0;">
                            <div style="font-size:11px;color:#aaa;margin-bottom:8px;font-weight:bold;letter-spacing:1px;">ADD CHANNEL</div>
                            <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:6px;">
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Frequency (MHz)</div>
                                    <input id="sdrAddFreq" type="text" placeholder="446.000"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Label</div>
                                    <input id="sdrAddLabel" type="text" placeholder="Channel name"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Bank</div>
                                    <input id="sdrAddBank" type="text" placeholder="e.g. Police, Fire"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Mode</div>
                                    <select id="sdrAddMode" style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;">
                                        <option value="">FM (default)</option>
                                        <option value="fm">FM — Land Mobile (±5 kHz)</option>
                                        <option value="nfm">NFM — Narrow FM (±2.5 kHz)</option>
                                        <option value="am">AM</option>
                                    </select></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Channel Width (kHz)</div>
                                    <select id="sdrAddBW" style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;">
                                        <option value="">Auto</option>
                                        <option value="6.25">6.25 kHz (Narrowband)</option>
                                        <option value="8.33">8.33 kHz (Aviation)</option>
                                        <option value="12.5">12.5 kHz (NFM)</option>
                                        <option value="25">25 kHz (FM Land Mobile)</option>
                                        <option value="30">30 kHz (FM)</option>
                                    </select></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">CTCSS / PL Tone (Hz)</div>
                                    <input id="sdrAddPL" type="number" placeholder="blank = off" step="0.1" min="0"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Sub-audio Filter (Hz)</div>
                                    <input id="sdrAddHPF" type="number" placeholder="blank = off" step="0.1" min="0" max="1000"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Squelch RMS (0.0–1.0)</div>
                                    <input id="sdrAddSq" type="number" placeholder="default" step="0.001" min="0" max="1"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                                <div><div style="font-size:10px;color:#888;margin-bottom:2px;">Gain (dB or "auto")</div>
                                    <input id="sdrAddGain" type="text" placeholder="auto"
                                           style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;color:#ddd;border-radius:3px;padding:4px 6px;font-size:12px;"></div>
                            </div>
                            <div style="display:flex;gap:6px;">
                                <button onclick="sdrAddChannel()"
                                        style="background:#006600;border:1px solid #00aa00;color:#fff;
                                               border-radius:4px;padding:3px 12px;font-size:11px;cursor:pointer;">Save</button>
                                <button onclick="sdrHideAddForm()"
                                        style="background:#1a1a1a;border:1px solid #444;color:#aaa;
                                               border-radius:4px;padding:3px 12px;font-size:11px;cursor:pointer;">Cancel</button>
                            </div>
                        </div>
                        <!-- Channel list -->
                        <div id="sdrChannelList" style="overflow-y:auto;flex:1;"></div>
                    </div>
                </div>

                <!-- YSF -->
                <div class="rsys-row src-item" id="ysfSection" onclick="ysfToggleAudio()">
                    <span class="src-badge b-ysf">YSF</span>
                    <span class="rsys-audio-dot" title="Audio"></span>
                    <div class="src-info">
                        <span id="ysfOfflineBadge" style="font-size:9px;font-weight:bold;background:#2a0000;border:1px solid #660000;color:#f88;border-radius:3px;padding:1px 5px;letter-spacing:0.5px;flex-shrink:0;">OFFLINE</span>
                        <span id="ysfGwStateBadge" style="display:none;font-size:9px;font-weight:bold;background:#2a2000;border:1px solid #665500;color:#fc8;border-radius:3px;padding:1px 5px;letter-spacing:0.5px;flex-shrink:0;">GW STANDBY</span>
                        <span id="ysfReflectorBadge" class="rsys-info-pill" style="display:none;"></span>
                        <span id="ysfSourceBadge" class="rsys-info-pill" style="display:none;"></span>
                    </div>
                    <span id="ysfRxCount" style="display:none;"></span>
                </div>

                </div>
                <!-- END UNIFIED RADIO SYSTEMS PANEL -->

                <!-- YSF REFLECTOR MODAL -->
                <div id="ysfModal" onclick="closeYsfModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(560px,96vw);max-height:90vh;
                                display:flex;flex-direction:column;position:relative;
                                box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <div style="display:flex;align-items:center;margin-bottom:10px;flex-shrink:0;gap:8px;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128251; YSF REFLECTORS</h3>
                            <button onclick="closeYsfModal()"
                                    style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#x2715;</button>
                        </div>
                        <input type="text" id="ysfSearchBox" placeholder="Search reflectors&#x2026;"
                               oninput="_renderYsfList()"
                               style="width:100%;box-sizing:border-box;background:#111;border:1px solid #444;
                                      color:#ddd;border-radius:4px;padding:6px 10px;font-size:12px;
                                      margin-bottom:10px;flex-shrink:0;">
                        <div id="ysfFavSection" style="display:none;flex-shrink:0;">
                            <div style="font-size:9px;color:#556;letter-spacing:1.2px;text-transform:uppercase;margin-bottom:4px;">Favorites</div>
                            <div id="ysfFavList" style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:10px;"></div>
                        </div>
                        <div id="ysfConnectStatus" style="display:none;margin-bottom:8px;padding:6px 10px;
                             border-radius:4px;font-size:12px;flex-shrink:0;"></div>
                        <div id="ysfReflectorList" style="overflow-y:auto;flex:1;font-size:12px;"></div>
                    </div>
                </div>

                <!-- SCANNER CALL LOG MODAL -->
                <div id="trModal" onclick="closeTrModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;overflow:hidden;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(560px,96vw);box-sizing:border-box;
                                max-height:90vh;display:flex;flex-direction:column;
                                position:relative;box-shadow:0 8px 32px rgba(0,0,0,0.7);overflow:hidden;">
                        <div style="flex-shrink:0;margin-bottom:10px;">
                            <div style="display:flex;align-items:center;margin-bottom:6px;">
                                <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128250; TRUNK RX</h3>
                                <button onclick="closeTrModal()"
                                        style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;flex-shrink:0;">&#10005;</button>
                            </div>
                            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;">
                                <select id="trSystemFilter"
                                        style="background:#111;border:1px solid #444;color:#ccc;border-radius:4px;
                                               font-size:11px;padding:2px 6px;flex:1;min-width:80px;max-width:140px;"
                                        onchange="_trSystemFilterChanged()">
                                    <option value="">All systems</option>
                                </select>
                                <select id="trTgFilter"
                                        style="background:#111;border:1px solid #444;color:#ccc;border-radius:4px;
                                               font-size:11px;padding:2px 6px;flex:1;min-width:80px;max-width:140px;"
                                        onchange="renderTrCalls()">
                                    <option value="">All TGs</option>
                                </select>
                                <button onclick="openTrImportModal()"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;
                                               padding:2px 7px;font-size:11px;cursor:pointer;white-space:nowrap;"
                                        title="Import RadioReference talkgroup CSV">&#128196; TG Import</button>
                                <button onclick="openTrConsoleModal()"
                                        style="background:#222;border:1px solid #444;color:#a5b4fc;border-radius:4px;
                                               padding:2px 7px;font-size:11px;cursor:pointer;white-space:nowrap;"
                                        title="Manage all talkgroups — block, avoid, enable">&#9783; Channels</button>
                                <label style="font-size:11px;color:#888;display:flex;align-items:center;gap:4px;cursor:pointer;margin-left:auto;">
                                    <input type="checkbox" id="trAutoplayChk" onchange="saveTrPrefs()"> Auto-play
                                </label>
                            </div>
                        </div>
                        <!-- Active channel strip -->
                        <div id="trModalCurrent" style="display:flex;align-items:center;gap:10px;
                             padding:8px 10px;background:#111;border-radius:6px;margin-bottom:10px;flex-shrink:0;">
                            <div style="flex:1;min-width:0;">
                                <div style="font-size:9px;color:#556;letter-spacing:1px;text-transform:uppercase;margin-bottom:3px;">Active Channel</div>
                                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                                    <span id="trModalTg" style="font-size:13px;font-weight:bold;color:#a5b4fc;font-family:monospace;">--</span>
                                    <span id="trModalSys" style="font-size:11px;color:#888;"></span>
                                    <span id="trModalPausedBadge" style="display:none;font-size:9px;font-weight:bold;
                                          background:#002800;border:1px solid #005500;color:#4f4;
                                          border-radius:3px;padding:1px 5px;letter-spacing:0.5px;">PAUSED</span>
                                    <span id="trModalLockedBadge" style="display:none;font-size:9px;font-weight:bold;
                                          background:#001a2a;border:1px solid #004488;color:#7cf;
                                          border-radius:3px;padding:1px 5px;letter-spacing:0.5px;">SYS LOCK</span>
                                    <span id="trModalLockedTgBadge" style="display:none;font-size:9px;font-weight:bold;
                                          background:#001a2a;border:1px solid #004488;color:#7cf;
                                          border-radius:3px;padding:1px 5px;letter-spacing:0.5px;">TG LOCK</span>
                                </div>
                            </div>
                            <div style="display:flex;gap:5px;flex-shrink:0;flex-wrap:wrap;justify-content:flex-end;">
                                <button onclick="trSkip()" title="Skip current call"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;">
                                    ⏭ Skip
                                </button>
                                <button onclick="trPauseToggle()" id="trPauseBtnModal"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;">
                                    ⏸ Pause
                                </button>
                                <button onclick="trAvoid()" id="trAvoidBtnModal" title="Avoid this talkgroup (cycles: indefinite→30m→60m→off)"
                                        style="background:#2a1010;border:1px solid #662222;color:#ff8888;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;">
                                    &#128683; <span id="trAvoidBtnModalLabel">Avoid</span>
                                </button>
                                <span id="trAvoidTimerModal" style="display:none;font-size:11px;color:#ff8888;font-weight:bold;white-space:nowrap;align-self:center;"></span>
                                <button onclick="trReplay()" id="trReplayBtn"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;"
                                        title="Replay last call">↩ Replay</button>
                                <button onclick="trLockSysToggle()" id="trLockSysBtn"
                                        style="background:#1a1a1a;border:1px solid #1a2a3a;color:#4a7a9a;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;"
                                        title="Lock to current system">📡 Sys</button>
                                <button onclick="trLockTgToggle()" id="trLockTgBtn"
                                        style="background:#1a1a1a;border:1px solid #1a2a3a;color:#4a7a9a;border-radius:4px;
                                               padding:3px 8px;font-size:11px;cursor:pointer;white-space:nowrap;"
                                        title="Lock to current talkgroup"># TG</button>
                            </div>
                        </div>
                        <!-- Audio player + audio controls -->
                        <div style="margin-bottom:10px;flex-shrink:0;" id="trPlayerWrap">
                            <audio id="trAudio" controls
                                   style="width:100%;height:36px;accent-color:#4fc3f7;background:#111;border-radius:4px;">
                            </audio>
                            <div style="display:flex;align-items:center;gap:8px;margin-top:6px;">
                                <div id="trNowPlaying" style="font-size:10px;color:#888;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                                    No call selected
                                </div>
                                <span id="trQueueBadge" style="font-size:10px;color:#666;flex-shrink:0;"></span>
                                <button onclick="trToggleNorm()" id="trNormBtn"
                                        title="Level normalize OFF — click to enable"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;padding:2px 8px;font-size:11px;cursor:pointer;white-space:nowrap;flex-shrink:0;">
                                    &#9632; Norm
                                </button>
                                <button onclick="trToggleFilter()" id="trFilterBtn"
                                        title="Voice filter OFF — click to enable"
                                        style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;padding:2px 8px;font-size:11px;cursor:pointer;white-space:nowrap;flex-shrink:0;">
                                    &#9636; Filter
                                </button>
                                <span style="font-size:10px;color:#666;">&#128264;</span>
                                <input type="range" id="trVolSlider" min="0" max="100" value="100"
                                       style="width:80px;accent-color:#4fc3f7;cursor:pointer;"
                                       oninput="setTrVolume(this.value)">
                                <span id="trVolDisplay" style="font-size:10px;color:#888;width:28px;text-align:right;">100%</span>
                            </div>
                        </div>
                        <!-- Call log -->
                        <div style="overflow-y:auto;flex:1;min-height:0;" id="trCallLog">
                            <div class="qt-empty">No calls received yet</div>
                        </div>
                    </div>
                </div>

                <!-- TG IMPORT MODAL -->
                <div id="trImportModal" onclick="closeTrImportModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:60000;background:rgba(0,0,0,0.7);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(420px,94vw);
                                max-height:80vh;display:flex;flex-direction:column;
                                box-shadow:0 8px 32px rgba(0,0,0,0.8);">
                        <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:12px;flex-shrink:0;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128196; TALKGROUP IMPORT</h3>
                            <button onclick="closeTrImportModal()"
                                    style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
                        </div>
                        <div style="font-size:11px;color:#888;margin-bottom:10px;flex-shrink:0;">
                            Import a RadioReference talkgroup CSV for a system. Replaces existing talkgroup data for that system.
                            Expected columns: <span style="color:#ccc;">Decimal, Hex, Mode, Alpha Tag, Description, Tag, Group</span>
                        </div>
                        <div style="display:flex;gap:6px;align-items:center;margin-bottom:10px;flex-shrink:0;flex-wrap:wrap;">
                            <input list="trImportSystemList" id="trImportSystem"
                                   placeholder="System short name (e.g. lcraboerne)"
                                   style="flex:1;min-width:160px;background:#111;border:1px solid #444;color:#ccc;
                                          border-radius:4px;font-size:11px;padding:3px 6px;">
                            <datalist id="trImportSystemList"></datalist>
                            <label style="background:#222;border:1px solid #444;color:#aaa;border-radius:4px;
                                          padding:3px 10px;font-size:11px;cursor:pointer;white-space:nowrap;">
                                &#128196; Choose CSV
                                <input type="file" id="trImportFile" accept=".csv,.txt" style="display:none;"
                                       onchange="onTrImportFileChosen()">
                            </label>
                        </div>
                        <div id="trImportFileName" style="font-size:10px;color:#666;margin-bottom:8px;flex-shrink:0;">No file chosen</div>
                        <button onclick="doTrImport()"
                                style="background:#1a2a1a;border:1px solid #2a6a2a;color:#88cc88;border-radius:4px;
                                       padding:6px 14px;font-size:12px;cursor:pointer;flex-shrink:0;margin-bottom:12px;">
                            &#9654; Import
                        </button>
                        <div style="overflow-y:auto;flex:1;min-height:0;">
                            <div class="qt-section-label" style="margin-bottom:6px;">Loaded Systems</div>
                            <div id="trTgSummary"><div class="qt-empty">No talkgroup data loaded</div></div>
                        </div>
                    </div>
                </div>

                <!-- TG CONSOLE MODAL -->
                <div id="trConsoleModal" onclick="closeTrConsoleModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(640px,96vw);
                                max-height:90vh;display:flex;flex-direction:column;
                                box-shadow:0 8px 32px rgba(0,0,0,0.8);">
                        <!-- TG console header: row 1 = title + close, row 2 = controls -->
                        <div style="display:flex;align-items:center;margin-bottom:6px;flex-shrink:0;gap:6px;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#9783; TALKGROUP CONSOLE</h3>
                            <button onclick="closeTrConsoleModal()"
                                    style="background:none;border:none;color:#888;font-size:20px;cursor:pointer;margin-left:auto;flex-shrink:0;">&#10005;</button>
                        </div>
                        <div style="display:flex;align-items:center;flex-wrap:wrap;gap:5px;margin-bottom:8px;flex-shrink:0;">
                            <select id="trConsoleSystem"
                                    style="background:#111;border:1px solid #444;color:#ccc;border-radius:4px;
                                           font-size:11px;padding:2px 6px;"
                                    onchange="renderTrConsole()">
                                <option value="">All systems</option>
                            </select>
                            <select id="trConsoleFilter"
                                    style="background:#111;border:1px solid #444;color:#ccc;border-radius:4px;
                                           font-size:11px;padding:2px 6px;"
                                    onchange="renderTrConsole()">
                                <option value="all">All</option>
                                <option value="active">Active only</option>
                                <option value="disabled">Disabled only</option>
                            </select>
                            <button onclick="trConsoleEnableAll()"
                                    style="background:#1a2a1a;border:1px solid #2a6a2a;color:#88cc88;border-radius:4px;
                                           padding:2px 8px;font-size:11px;cursor:pointer;">Enable All</button>
                            <button onclick="trConsoleDisableAll()"
                                    style="background:#2a1a1a;border:1px solid #6a2a2a;color:#cc8888;border-radius:4px;
                                           padding:2px 8px;font-size:11px;cursor:pointer;">Disable All</button>
                        </div>
                        <div style="font-size:10px;color:#666;margin-bottom:8px;flex-shrink:0;">
                            Disabled talkgroups are silently dropped. Click a button to toggle.
                        </div>
                        <div style="overflow-y:auto;flex:1;min-height:0;" id="trConsoleGrid">
                            <div class="qt-empty">No talkgroups known yet — import a CSV or wait for calls</div>
                        </div>
                    </div>
                </div>

                <!-- STATUS STRIP -->
                <div class="collapse-panel svc-strip-panel">
                    <div class="status-strip">
                        <span class="strip-item"><span class="svc-dot" id="dot_stfu"></span>STFU <span id="svc_stfu" class="svc-text-off">--</span></span>
                        <span class="strip-item"><span class="svc-dot" id="dot_mmdvm"></span>MMDVM <span id="svc_mmdvm" class="svc-text-off">--</span></span>
                        <span class="strip-item"><span class="svc-dot" id="dot_analog"></span>AB <span id="svc_analog" class="svc-text-off">--</span></span>
                        <span class="strip-item"><span class="svc-dot" id="dot_usrp"></span>USRP <span id="svc_usrp" class="svc-text-off">--</span></span>
                        <span class="strip-item"><span class="svc-dot" id="dot_ysf"></span>YSF <span id="svc_ysf" class="svc-text-off">--</span></span>
                        <span class="strip-item strip-bw" id="bwWidget" title="Network bandwidth (all interfaces)">
                            <span class="bw-arrow bw-down">&#9660;</span><span id="bwRx">--</span>
                            <span class="bw-arrow bw-up">&#9650;</span><span id="bwTx">--</span>
                        </span>
                    </div>
                </div>

                <!-- QUICK TUNE MODAL -->
                <div id="quickTuneModal" onclick="closeQuickTuneModalIfBackdrop(event)"
                     style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                            align-items:center;justify-content:center;">
                    <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                                padding:16px 20px;width:min(480px,94vw);box-sizing:border-box;overflow:hidden;
                                max-height:85vh;display:flex;flex-direction:column;
                                position:relative;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
                        <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:12px;flex-shrink:0;position:sticky;top:0;background:#1a1a1a;z-index:1;padding-bottom:8px;border-bottom:1px solid #333;">
                            <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#9733; QUICK TUNE</h3>
                            <button onclick="closeQuickTuneModal()"
                                    style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
                        </div>
                        <div style="overflow-y:auto;flex:1;min-height:0;">
                            <div class="qt-grid">
                                <div>
                                    <div class="qt-section-label">TGIF Favorites</div>
                                    <div id="favsTGIF"><div class="qt-empty">None saved</div></div>
                                </div>
                                <div>
                                    <div class="qt-section-label">BM Favorites</div>
                                    <div id="favsBM"><div class="qt-empty">None saved</div></div>
                                </div>
                            </div>
                            <div class="qt-section-label" style="margin-top:10px;">Recent</div>
                            <div id="tuneHistory"><div class="qt-empty">No history yet</div></div>
                        </div>
                    </div>
                </div>

            </div>

        <!-- BOTTOM VOL BAR -->
        <div id="uniVolBar" class="uni-vol-bar">
            <span id="uni-vol-src" class="uni-vol-src b-dmr">DMR</span>
            <input type="range" id="uni-vol-slider" class="uni-vol-slider" min="0" max="100" value="100"
                   oninput="volBarChange(this.value)">
            <span id="uni-vol-pct" class="uni-vol-pct">100%</span>
        </div>
        </div>
    </div>

    <!-- SETTINGS MODAL -->
    <div id="settingsModal" onclick="if(event.target===this)closeSettingsModal()"
         style="display:none;position:fixed;inset:0;z-index:60000;background:rgba(0,0,0,0.7);
                align-items:flex-start;justify-content:center;overflow-y:auto;padding:20px 0;">
        <div style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                    width:min(520px,96vw);box-sizing:border-box;padding:20px;
                    margin:auto;box-shadow:0 8px 32px rgba(0,0,0,0.8);">
            <!-- Header -->
            <div style="display:flex;align-items:center;margin-bottom:20px;">
                <h2 style="margin:0;font-size:15px;color:#aaa;letter-spacing:1px;">&#9881; SETTINGS</h2>
                <button onclick="closeSettingsModal()"
                        style="margin-left:auto;background:none;border:none;color:#888;font-size:22px;cursor:pointer;">&#10005;</button>
            </div>

            <!-- APPEARANCE -->
            <div style="margin-bottom:24px;">
                <div style="font-size:9px;color:#666;letter-spacing:1.5px;margin-bottom:12px;
                            border-bottom:1px solid #2a2a2a;padding-bottom:6px;">APPEARANCE</div>
                <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;" id="themeGrid">
                    <button onclick="setTheme('')"     id="theme-btn-classic"  class="theme-btn">
                        <span class="theme-swatch" style="background:linear-gradient(135deg,#141414 50%,#1a1a1a 50%);border-color:#2a2a2a;"></span>
                        <span>Classic</span>
                    </button>
                    <button onclick="setTheme('midnight')" id="theme-btn-midnight" class="theme-btn">
                        <span class="theme-swatch" style="background:linear-gradient(135deg,#000 50%,#0a0a0a 50%);border-color:#1a1a1a;"></span>
                        <span>Midnight</span>
                    </button>
                    <button onclick="setTheme('warm')"    id="theme-btn-warm"     class="theme-btn">
                        <span class="theme-swatch" style="background:linear-gradient(135deg,#130e08 50%,#181108 50%);border-color:#2e1f0e;"></span>
                        <span>Warm</span>
                    </button>
                    <button onclick="setTheme('glass')"   id="theme-btn-glass"    class="theme-btn">
                        <span class="theme-swatch" style="background:linear-gradient(135deg,#0e1520 30%,rgba(255,255,255,0.08) 100%);border-color:rgba(255,255,255,0.2);"></span>
                        <span>Glass</span>
                    </button>
                </div>
            </div>

            <!-- LOGS -->
            <div style="margin-bottom:24px;">
                <div style="font-size:9px;color:#666;letter-spacing:1.5px;margin-bottom:10px;
                            border-bottom:1px solid #2a2a2a;padding-bottom:6px;">LOGS &amp; HISTORY</div>
                <div style="display:flex;flex-wrap:wrap;gap:8px;">
                    <button onclick="closeSettingsModal();openDispatchModal()"
                            style="background:#111;border:1px solid #333;color:#aaa;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#128225; Dispatch Log
                    </button>
                    <button onclick="closeSettingsModal();openLastHeardModal()"
                            style="background:#111;border:1px solid #333;color:#aaa;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#128251; Last Heard
                    </button>
                    <button onclick="closeSettingsModal();openLogModal()"
                            style="background:#111;border:1px solid #333;color:#aaa;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#128203; Log Viewer
                    </button>
                </div>
            </div>

            <!-- SERVICES -->
            <div style="margin-bottom:8px;">
                <div style="font-size:9px;color:#666;letter-spacing:1.5px;margin-bottom:10px;
                            border-bottom:1px solid #2a2a2a;padding-bottom:6px;">SERVICES</div>
                <div style="font-size:10px;color:#555;margin-bottom:8px;">Restart requires a valid API key configured on the server.</div>
                <div style="display:flex;flex-wrap:wrap;gap:8px;">
                    <button onclick="action('/api/restart','Restarting STFU...')"
                            style="background:#1a0a0a;border:1px solid #442222;color:#cc6666;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#8634; Restart STFU
                    </button>
                    <button onclick="action('/api/restart_ab','Restarting Analog Bridge...')"
                            style="background:#1a0a0a;border:1px solid #442222;color:#cc6666;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#8634; Restart Analog
                    </button>
                    <button onclick="action('/api/restart_mmdvm','Restarting MMDVM...')"
                            style="background:#1a0a0a;border:1px solid #442222;color:#cc6666;border-radius:5px;
                                   padding:8px 14px;font-size:12px;cursor:pointer;flex:1;min-width:130px;">
                        &#8634; Restart MMDVM
                    </button>
                </div>
            </div>
        </div>
    </div>

    <!-- DISPATCH LOG MODAL -->
    <div id="dispatchLogModal" onclick="if(event.target===this)closeDispatchModal()"
         style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                align-items:center;justify-content:center;">
        <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                    padding:16px 20px;width:min(680px,96vw);max-height:85vh;
                    display:flex;flex-direction:column;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
            <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:10px;flex-shrink:0;">
                <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128225; DISPATCH LOG</h3>
                <button onclick="closeDispatchModal()"
                        style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
            </div>
            <div class="dispatch-log" id="dispatchLog" style="flex:1;overflow-y:auto;"></div>
        </div>
    </div>

    <!-- LAST HEARD MODAL -->
    <div id="lastHeardModal" onclick="if(event.target===this)closeLastHeardModal()"
         style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                align-items:center;justify-content:center;">
        <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                    padding:16px 20px;width:min(680px,96vw);max-height:85vh;
                    display:flex;flex-direction:column;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
            <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:10px;flex-shrink:0;">
                <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128251; LAST HEARD</h3>
                <button onclick="closeLastHeardModal()"
                        style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
            </div>
            <div class="lh-table-wrap" style="overflow:auto;flex:1;">
                <table id="lastHeardTable">
                    <thead>
                        <tr>
                            <th>TIME</th><th>CALLSIGN</th><th>DMR ID</th>
                            <th>TG</th><th>TG NAME</th><th>NET</th>
                        </tr>
                    </thead>
                    <tbody id="lastHeardBody">
                        <tr><td colspan="6" style="color:#777;padding:8px;">Loading...</td></tr>
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <!-- LOG VIEWER MODAL -->
    <div id="logViewerModal" onclick="if(event.target===this)closeLogModal()"
         style="display:none;position:fixed;inset:0;z-index:50000;background:rgba(0,0,0,0.6);
                align-items:center;justify-content:center;">
        <div class="modal-panel" style="background:#1a1a1a;border:1px solid #444;border-radius:10px;
                    padding:16px 20px;width:min(860px,96vw);max-height:85vh;
                    display:flex;flex-direction:column;box-shadow:0 8px 32px rgba(0,0,0,0.7);">
            <div class="modal-header-row" style="display:flex;align-items:center;margin-bottom:10px;flex-shrink:0;">
                <h3 style="margin:0;font-size:14px;color:#aaa;letter-spacing:1px;">&#128203; LOG VIEWER</h3>
                <button onclick="closeLogModal()"
                        style="margin-left:auto;background:none;border:none;color:#888;font-size:20px;cursor:pointer;">&#10005;</button>
            </div>
            <div class="log-tabs" style="flex-shrink:0;">
                <div class="log-tab tab-mmdvm active" onclick="selectTab('mmdvm',    this)">MMDVM</div>
                <div class="log-tab tab-analog"       onclick="selectTab('analog',   this)">Analog</div>
                <div class="log-tab tab-stfu"         onclick="selectTab('stfu',     this)">STFU</div>
                <div class="log-tab tab-watchdog"     onclick="selectTab('watchdog', this)">Watchdog</div>
            </div>
            <div class="log-controls" style="flex-shrink:0;">
                <label>Lines:</label>
                <input type="number" id="logLines" value="50" min="10" max="500" step="10">
                <button onclick="fetchLog()">&#8634; Refresh</button>
                <button class="btn-autoscroll on" id="btnAutoScroll" onclick="toggleAutoScroll()">&#11015; Auto</button>
            </div>
            <div class="log-file-label" id="logFileLabel" style="flex-shrink:0;"></div>
            <div id="logFileContent" style="flex:1;overflow-y:auto;">Select a tab to load...</div>
        </div>
    </div>

    <script>
        // -------------------------
        // SSE - ACTIVE TX
        // -------------------------
        function connectSSE() {
            const es = new EventSource('/api/stream');
            es.onmessage = function(e) {
                const data = JSON.parse(e.data);
                if (data.event === 'tx_start') {
                    const cs = data.callsign || data.dmr_id || 'UNKNOWN';
                    document.getElementById('dmrSection').classList.add('active');
                    document.getElementById('dmrSection').classList.add('rx-active');
                    if (typeof setVolBarSrc === 'function') setVolBarSrc('dmr');
                    ['btnMonitor', 'mobBtnDmrMonitor'].forEach(function(id) {
                        const b = document.getElementById(id);
                        if (b && b.classList.contains('active')) b.classList.add('streaming');
                    });
                    document.getElementById('dmrActiveCall').textContent = cs;
                    document.getElementById('txCallsign').textContent    = cs;
                    document.getElementById('txDetail').textContent      = 'TG: ' + data.tg + (data.tg_name ? ' → ' + data.tg_name : '');
                    document.getElementById('txTime').textContent        = 'Since ' + data.started;
                    log('TX: ' + cs + ' → TG ' + data.tg, 'ok');
                    if (data.tg !== _activeDmrTg) {
                        if (_activeDmrTg) _showDmrToast(_activeDmrTg, _activeDmrTgName, null, 'disconnect');
                        _activeDmrTg     = data.tg;
                        _activeDmrTgName = data.tg_name;
                        _showDmrToast(data.tg, data.tg_name, null, 'connect');
                    }
                    if (lastHeardOpen) pollLastHeard();
                } else if (data.event === 'tx_end') {
                    document.getElementById('dmrSection').classList.remove('active');
                    document.getElementById('dmrSection').classList.remove('rx-active');
                    ['btnMonitor', 'mobBtnDmrMonitor'].forEach(function(id) {
                        const b = document.getElementById(id);
                        if (b) b.classList.remove('streaming');
                    });
                    document.getElementById('dmrActiveCall').textContent = '';
                    document.getElementById('txCallsign').textContent    = 'STANDBY';
                    document.getElementById('txDetail').textContent      = '—';
                    document.getElementById('txTime').innerHTML          = '&nbsp;';
                    if (lastHeardOpen) pollLastHeard();
                } else if (data.event === 'tr_call') {
                    _onTrCall(data);
                } else if (data.event === 'sdr_state') {
                    _onSdrState(data);
                } else if (data.event === 'sdr_freq_change') {
                    _onSdrFreqChange(data);
                } else if (data.event === 'sdr_freq_clear') {
                    if (_sdrActivateTimer) { clearTimeout(_sdrActivateTimer); _sdrActivateTimer = null; }
                    if (_sdrClearTimer)    { clearTimeout(_sdrClearTimer);    _sdrClearTimer    = null; }
                    _sdrActive = false;
                    document.getElementById('sdrSection').classList.remove('rx-active');
                    _sdrSetSignalBars(null);
                    _updateSdrDisplay();
                    _updateSdrAudioBtn();
                } else if (data.event === 'sdr_audio_stats') {
                    // out_samples no longer used for lag (replaced by buffered.end - currentTime)
                } else if (data.event === 'sdr_signal') {
                    _onSdrSignal(data);
                } else if (data.event === 'sdr_channels_update') {
                    _onSdrChannelsUpdate(data);
                } else if (data.event === 'sdr_hold_update') {
                    _onSdrChannelsUpdate(data);
                }
            };
            es.onerror = function() { setTimeout(connectSSE, 5000); };
        }

        // -------------------------
        // RX MONITOR
        // -------------------------
        // -------------------------
        // VOLUME
        // -------------------------
        var _dmrMuted = false;
        var _asMuted  = false;

        function setVolume(val) {
            val = parseInt(val);
            document.getElementById('volDisplay').textContent = val + '%';
            document.getElementById('volSlider').value = val;
            document.getElementById('volSlider').style.setProperty('--vol-pct', val + '%');
            if (!_dmrMuted && dvsp && dvsp.player)
                dvsp.player.volume((_trDucking ? val * TR_DUCK_LEVEL : val) / 100);
            localStorage.setItem('rxVolume', val);
        }


        // ── Audio overlay ────────────────────────────────────────────
        function toggleAudioOverlay() {
            document.getElementById('audioOverlay').classList.toggle('open');
        }
        function closeAudioOverlayIfBackdrop(e) {
            if (e.target === document.getElementById('audioOverlay')) toggleAudioOverlay();
        }

        function toggleMuteDmr() {
            _dmrMuted = !_dmrMuted;
            const btn = document.getElementById('dmrMuteBtn');
            btn.textContent = _dmrMuted ? 'Unmute' : 'Mute';
            btn.style.color = _dmrMuted ? '#f88' : '#aaa';
            btn.style.borderColor = _dmrMuted ? '#f44' : '#444';
            const vol = _dmrMuted ? 0 : parseInt(document.getElementById('volSlider').value) / 100;
            if (dvsp && dvsp.player) dvsp.player.volume(vol);
            const mob = document.getElementById('mobBtnDmrMonitor');
            if (mob) { mob.classList.toggle('muted', _dmrMuted); mob.textContent = _dmrMuted ? '🔇 DMR' : '📢 DMR'; }
        }

        function toggleMuteAllstar() {
            _asMuted = !_asMuted;
            const btn = document.getElementById('asMuteBtn');
            btn.textContent = _asMuted ? 'Unmute' : 'Mute';
            btn.style.color = _asMuted ? '#f88' : '#aaa';
            btn.style.borderColor = _asMuted ? '#f44' : '#444';
            const vol = _asMuted ? 0 : parseInt(document.getElementById('asVolSlider').value);
            if (asPlayer) asPlayer.setVolume(vol);
            const mob = document.getElementById('mobBtnAsMonitor');
            if (mob) { mob.classList.toggle('muted', _asMuted); mob.textContent = _asMuted ? '🔇 Allstar' : '📢 Allstar'; }
        }

        function applyStoredVolume() {
            const dmrVol = localStorage.getItem('rxVolume');
            if (dmrVol !== null) {
                document.getElementById('volSlider').value = dmrVol;
                setVolume(dmrVol);
            }
            const asVol = localStorage.getItem('asVolume');
            if (asVol !== null) {
                document.getElementById('asVolSlider').value = asVol;
                setAllstarVolume(asVol);
            }
        }

        // -------------------------
        // DMR AUDIO — AudioWorklet ring-buffer player
        // -------------------------
        const WORKLET_CODE = `
class PCMRingProcessor extends AudioWorkletProcessor {
    constructor(options) {
        super();
        const sr = (options && options.processorOptions && options.processorOptions.sampleRate) || 8000;
        this._size  = sr * 3;
        this._buf   = new Float32Array(this._size);
        this._w     = 0;
        this._r     = 0;
        this._underruns   = 0;
        this._frame       = 0;
        this._reportEvery = Math.round(sr / 4);
        this._gateEnabled = false;
        this._gateOpen    = false;
        this._gateGain    = 0;
        // Track when audio last arrived so underruns during silence are ignored.
        // _silenceFrames counts consecutive silent render cycles; underruns only
        // count when this is below the threshold (i.e. signal was recently active).
        this._silenceFrames   = 0;
        this._silenceThreshold = Math.round(sr * 0.5);  // 500ms of silence = inactive
        this.port.onmessage = ({ data }) => {
            if (!data) return;
            if (data.pcm) {
                const pcm = data.pcm;
                for (let i = 0; i < pcm.length; i++) {
                    this._buf[this._w] = pcm[i];
                    this._w = (this._w + 1) % this._size;
                }
                this._silenceFrames = 0;  // reset silence counter on new data
            }
            if (data.gate !== undefined) this._gateEnabled = data.gate;
        };
    }
    get _avail() { return (this._w - this._r + this._size) % this._size; }
    process(inputs, outputs) {
        const out   = outputs[0][0];
        const n     = out.length;
        const avail = this._avail;
        if (avail < n) {
            out.fill(0);
            this._silenceFrames += n;
            if (this._silenceFrames <= this._silenceThreshold) {
                this._underruns++;
                this.port.postMessage({ underrun: true, buffered: avail, underruns: this._underruns });
            }
        } else {
            for (let i = 0; i < n; i++) {
                out[i]  = this._buf[this._r];
                this._r = (this._r + 1) % this._size;
            }
            if (this._gateEnabled) {
                let sumSq = 0;
                for (let i = 0; i < n; i++) sumSq += out[i] * out[i];
                const rms = Math.sqrt(sumSq / n);
                if (rms > 0.008) this._gateOpen = true;
                if (rms < 0.003) this._gateOpen = false;
                const target = this._gateOpen ? 1.0 : 0.0;
                for (let i = 0; i < n; i++) {
                    if (this._gateGain < target) this._gateGain = Math.min(target, this._gateGain + 0.05);
                    else this._gateGain = Math.max(target, this._gateGain - 0.002);
                    out[i] *= this._gateGain;
                }
            }
        }
        this._frame += n;
        if (this._frame % this._reportEvery < n) {
            this.port.postMessage({ stats: { buffered: this._avail, underruns: this._underruns } });
        }
        return true;
    }
}
registerProcessor('pcm-ring-processor', PCMRingProcessor);
`;

        class WorkletPlayer {
            constructor(sampleRate, onStats) {
                this.sampleRate  = sampleRate || 8000;
                this.option      = { sampleRate: this.sampleRate };  // DVSwitchPlayer reads this
                this._onStats    = onStats || null;
                this.audioCtx    = null;
                this.workletNode = null;
                this.gainNode    = null;
                this._ready      = false;
                this._queue      = [];
            }
            async init() {
                this.audioCtx = new (window.AudioContext || window.webkitAudioContext)({
                    sampleRate:  this.sampleRate,
                    latencyHint: 'interactive',
                });
                this.gainNode = this.audioCtx.createGain();
                this.gainNode.gain.value = 1;
                this.gainNode.connect(this.audioCtx.destination);

                const blob = new Blob([WORKLET_CODE], { type: 'application/javascript' });
                const url  = URL.createObjectURL(blob);
                await this.audioCtx.audioWorklet.addModule(url);
                URL.revokeObjectURL(url);

                this.workletNode = new AudioWorkletNode(this.audioCtx, 'pcm-ring-processor', {
                    processorOptions:   { sampleRate: this.sampleRate },
                    numberOfInputs:     0,
                    numberOfOutputs:    1,
                    outputChannelCount: [1],
                });
                this.workletNode.port.onmessage = ({ data }) => {
                    if (data && data.stats && this._onStats) this._onStats(data.stats);
                };
                this.workletNode.connect(this.gainNode);

                this._ready = true;
                for (const chunk of this._queue) this._post(chunk);
                this._queue = [];
            }
            feed(uint8) {
                const int16   = new Int16Array(uint8.buffer, uint8.byteOffset, uint8.byteLength >> 1);
                const float32 = new Float32Array(int16.length);
                for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768;
                if (this._ready) this._post(float32);
                else             this._queue.push(float32);
            }
            _post(f32) {
                this.workletNode.port.postMessage({ pcm: f32 }, [f32.buffer]);
            }
            volume(v) { if (this.gainNode) this.gainNode.gain.value = v; }
            play()    { /* audio is continuous via worklet process() */ }
            stop()    {
                this._ready = false;
                this._queue = [];
                if (this.audioCtx) { this.audioCtx.close(); this.audioCtx = null; }
                this.workletNode = null;
                this.gainNode    = null;
            }
        }

        var _workletPlayer = null;  // reference held so gate/stats can reach it

        function updateAudioStats(stats) {
            const el = document.getElementById('audioStats');
            if (!el) return;
            const ms = Math.round((stats.buffered || 0) / 8000 * 1000);
            el.textContent = 'Buffer: ' + ms + 'ms | Underruns: ' + (stats.underruns || 0);
            el.style.color = stats.underruns > 0 ? '#f80' : '#444';
        }

        function setGate(enabled) {
            if (_workletPlayer && _workletPlayer.workletNode)
                _workletPlayer.workletNode.port.postMessage({ gate: enabled });
            localStorage.setItem('rxGate', enabled ? '1' : '0');
        }

        var shelfFilter = null;
        var notchFilter = null;
        var hpFilter    = null;
        var presFilter  = null;
        var compressor  = null;

        function setupAudioFilters(player) {
            if (!player || !player.audioCtx) return;
            if (hpFilter) return;
            const ctx = player.audioCtx;

            shelfFilter = ctx.createBiquadFilter();
            shelfFilter.type = 'lowshelf';
            shelfFilter.frequency.value = 200;
            shelfFilter.gain.value      = -9;

            notchFilter = ctx.createBiquadFilter();
            notchFilter.type = 'peaking';
            notchFilter.frequency.value = 150;
            notchFilter.Q.value         = 2.0;
            notchFilter.gain.value      = -6;

            hpFilter = ctx.createBiquadFilter();
            hpFilter.type    = 'highpass';
            hpFilter.Q.value = 0.7;

            // Wider presence (Q 0.7 vs 1.0) for more natural speech restoration
            presFilter = ctx.createBiquadFilter();
            presFilter.type = 'peaking';
            presFilter.frequency.value = 2500;
            presFilter.Q.value         = 0.7;

            // Lighter compression: 3:1 ratio, -20 dBFS threshold, softer knee
            compressor = ctx.createDynamicsCompressor();
            compressor.threshold.value = -20;
            compressor.knee.value      = 8;
            compressor.ratio.value     = 3;
            compressor.attack.value    = 0.003;
            compressor.release.value   = 0.45;

            // gainNode → shelf → notch → hp → presence → compressor → destination
            player.gainNode.disconnect();
            player.gainNode.connect(shelfFilter);
            shelfFilter.connect(notchFilter);
            notchFilter.connect(hpFilter);
            hpFilter.connect(presFilter);
            presFilter.connect(compressor);
            compressor.connect(ctx.destination);

            hpFilter.frequency.value = parseInt(document.getElementById('hpfSlider').value);
            presFilter.gain.value    = parseFloat(document.getElementById('presSlider').value);
        }

        function setHpFilter(val) {
            val = parseInt(val);
            const pct = ((val - 100) / 500 * 100).toFixed(1);
            document.getElementById('hpfDisplay').textContent = val + ' Hz';
            document.getElementById('hpfSlider').value = val;
            document.getElementById('hpfSlider').style.setProperty('--hpf-pct', pct + '%');
            if (hpFilter) hpFilter.frequency.value = val;
            localStorage.setItem('rxHpFilter', val);
        }

        function setPresence(val) {
            val = parseFloat(val);
            const pct = (val / 12 * 100).toFixed(1);
            document.getElementById('presDisplay').textContent = val === 0 ? '0 dB' : '+' + val.toFixed(1) + ' dB';
            document.getElementById('presSlider').value = val;
            document.getElementById('presSlider').style.setProperty('--pres-pct', pct + '%');
            if (presFilter) presFilter.gain.value = val;
            localStorage.setItem('rxPresence', val);
        }

        function applyStoredFilters() {
            const hpVal   = parseInt(localStorage.getItem('rxHpFilter')  ?? 220);
            const presVal = parseFloat(localStorage.getItem('rxPresence') ?? 0);
            const gateOn  = localStorage.getItem('rxGate') === '1';
            document.getElementById('hpfSlider').value  = hpVal;
            document.getElementById('presSlider').value = presVal;
            if (document.getElementById('gateToggle')) document.getElementById('gateToggle').checked = gateOn;
            setHpFilter(hpVal);
            setPresence(presVal);
        }

        var dvsp = null;
        function _syncDmrMonitorBtns(active) {
            ['btnMonitor', 'mobBtnDmrMonitor'].forEach(id => {
                const el = document.getElementById(id);
                if (el) el.classList.toggle('active', active);
            });
            const row = document.getElementById('dmrSection');
            if (row) row.classList.toggle('audio-on', active);
        }

        async function toggleMonitor(btn) {
            if (dvsp && dvsp.isPlaying()) {
                dvsp.stop();
                // WorkletPlayer.stop() closes the AudioContext; reset filter refs
                // so setupAudioFilters() will rewire them on next play.
                hpFilter = shelfFilter = notchFilter = presFilter = compressor = null;
                _syncDmrMonitorBtns(false);
                log('RX Monitor stopped', 'warn');
            } else {
                if (!dvsp) {
                    dvsp = new DVSwitchPlayer({{ dvswitchplayer_port }}, document.createElement('button'));
                    dvsp.socketURL = '{{ audio_ws_url }}';
                    dvsp.ws = null;
                }
                // (Re-)create the WorkletPlayer each time so the AudioContext is fresh.
                _workletPlayer = new WorkletPlayer(dvsp.sampleRate, updateAudioStats);
                try {
                    await _workletPlayer.init();
                    dvsp.player = _workletPlayer;
                    setupAudioFilters(_workletPlayer);
                    // Restore gate state
                    const gateOn = localStorage.getItem('rxGate') === '1';
                    if (gateOn) setGate(true);
                } catch(e) {
                    log('AudioWorklet init failed: ' + e, 'error');
                    _workletPlayer = null;
                }
                applyStoredVolume();
                dvsp.play();
                _syncDmrMonitorBtns(true);
                log('RX Monitor started', 'ok');
            }
        }

        // -------------------------
        // LAST HEARD
        // -------------------------
        var lastHeardOpen  = false;
        var lastHeardTimer = null;

        function openLastHeardModal() {
            document.getElementById('lastHeardModal').style.display = 'flex';
            lastHeardOpen = true;
            pollLastHeard();
            if (!lastHeardTimer) lastHeardTimer = setInterval(pollLastHeard, 10000);
        }
        function closeLastHeardModal() {
            document.getElementById('lastHeardModal').style.display = 'none';
            lastHeardOpen = false;
            clearInterval(lastHeardTimer);
            lastHeardTimer = null;
        }

        async function pollLastHeard() {
            try {
                const res  = await fetch('/api/lastheard');
                const rows = await res.json();
                const body = document.getElementById('lastHeardBody');
                if (!rows.length) {
                    body.innerHTML = '<tr><td colspan="6" style="color:#777; padding:6px;">No activity yet today</td></tr>';
                    return;
                }
                body.innerHTML = rows.map(r => {
                    const utcStr = r.time.replace(' ', 'T') + 'Z';
                    const localTime = new Date(utcStr).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false});
                    const tgSafe = String(r.tg).replace(/'/g, "\\'");
                    return `
                    <tr onclick="tuneFromLastHeard('${tgSafe}')" style="cursor:pointer;" title="Click to tune to TG ${tgSafe}">
                        <td class="lh-time">${localTime}</td>
                        <td class="lh-callsign">${r.callsign}</td>
                        <td class="lh-dmrid">${r.dmr_id || ''}</td>
                        <td class="lh-tg">${r.tg}</td>
                        <td class="lh-tgname">${r.tg_name || ''}</td>
                        <td class="${r.source === 'BM' ? 'lh-bm' : 'lh-tgif'}">${r.source}</td>
                    </tr>`;
                }).join('');
            } catch(e) { log('Last heard error: ' + e, 'error'); }
        }

        // -------------------------
        // LOG VIEWER
        // -------------------------
        var currentLog      = 'mmdvm';
        var autoScroll      = true;
        var logViewerOpen   = false;
        var logPollTimer    = null;
        var dispatchLogOpen = false;

        function openDmrModal() {
            document.getElementById('dmrModal').style.display = 'flex';
            loadDmrFavs();
        }
        function closeDmrModal() {
            document.getElementById('dmrModal').style.display = 'none';
        }
        function closeDmrModalIfBackdrop(e) {
            if (e.target === document.getElementById('dmrModal')) closeDmrModal();
        }

        async function loadDmrFavs() {
            const el = document.getElementById('dmrFavList');
            if (!el) return;
            try {
                const res  = await fetch('/api/favorites');
                const favs = await res.json();
                const network = currentMode === 'BrandMeister' ? 'BM' : 'TGIF';
                const list = (favs[network] || []);
                if (!list.length) {
                    el.innerHTML = '<div class="qt-empty" style="font-size:10px;">None saved</div>';
                    return;
                }
                el.innerHTML = list.map(f => {
                    const label = f.tg + (f.name ? ' · ' + f.name : '');
                    return `<div class="fav-entry">
                        <button class="btn-fav-tune" onclick="dmrFavTune('${f.tg}')" title="${label}">${label}</button>
                        <button class="btn-fav-del" onclick="dmrRemoveFav('${network}','${f.tg}')">&#10005;</button>
                    </div>`;
                }).join('');
            } catch(e) { el.innerHTML = '<div class="qt-empty" style="font-size:10px;color:#f88;">Load error</div>'; }
        }

        function dmrFavTune(tg) {
            document.getElementById('tgInput').value = tg;
            tuneTG();
        }

        async function dmrRemoveFav(network, tg) {
            try {
                await fetch('/api/favorites/' + network + '/' + tg, {method: 'DELETE'});
                loadDmrFavs();
            } catch(e) {}
        }

        function openSettingsModal()  {
            document.getElementById('settingsModal').style.display = 'flex';
            _updateThemeBtns();
        }
        function closeSettingsModal() { document.getElementById('settingsModal').style.display = 'none'; }

        function setTheme(name) {
            if (name) document.body.setAttribute('data-theme', name);
            else       document.body.removeAttribute('data-theme');
            localStorage.setItem('appTheme', name);
            _updateThemeBtns();
        }
        function _updateThemeBtns() {
            const cur = document.body.getAttribute('data-theme') || '';
            ['classic','midnight','warm','glass'].forEach(t => {
                const btn = document.getElementById('theme-btn-' + (t === 'classic' ? 'classic' : t));
                if (!btn) return;
                btn.classList.toggle('active', (t === 'classic' ? '' : t) === cur);
            });
        }
        (function _applyStoredTheme() {
            const t = localStorage.getItem('appTheme') || '';
            if (t) document.body.setAttribute('data-theme', t);
        })();

        function openDispatchModal()  { document.getElementById('dispatchLogModal').style.display = 'flex'; }
        function closeDispatchModal() { document.getElementById('dispatchLogModal').style.display = 'none'; }

        function openLogModal() {
            document.getElementById('logViewerModal').style.display = 'flex';
            fetchLog();
            if (!logPollTimer) logPollTimer = setInterval(fetchLog, 5000);
        }
        function closeLogModal() {
            document.getElementById('logViewerModal').style.display = 'none';
            clearInterval(logPollTimer);
            logPollTimer = null;
        }

        function selectTab(logKey, el) {
            document.querySelectorAll('.log-tab').forEach(t => t.classList.remove('active'));
            el.classList.add('active');
            currentLog = logKey;
            fetchLog();
        }

        function toggleAutoScroll() {
            autoScroll = !autoScroll;
            const btn = document.getElementById('btnAutoScroll');
            btn.textContent = '⬇ Auto ' + (autoScroll ? 'ON' : 'OFF');
            btn.classList.toggle('on', autoScroll);
        }

        async function fetchLog() {
            const lines = document.getElementById('logLines').value || 50;
            try {
                const res  = await fetch(`/api/log/${currentLog}?lines=${lines}`);
                const data = await res.json();
                document.getElementById('logFileLabel').textContent = data.path;
                const content = document.getElementById('logFileContent');
                content.innerHTML = '';
                data.lines.forEach(line => {
                    const div = document.createElement('div');
                    const lo  = line.toLowerCase();
                    if      (lo.includes('error') || lo.includes('fail')) div.className = 'log-line-error';
                    else if (lo.includes('warn'))                          div.className = 'log-line-warn';
                    else if (lo.includes('debug'))                         div.className = 'log-line-debug';
                    else                                                   div.className = 'log-line-info';
                    div.textContent = line;
                    content.appendChild(div);
                });
                if (autoScroll) content.scrollTop = content.scrollHeight;
            } catch(e) {
                document.getElementById('logFileContent').textContent = 'Error: ' + e;
            }
        }

        // -------------------------
        // ---- SDR SCANNER ----
        var _sdrAudioEnabled  = false;
        var _sdrActive        = false;
        var _sdrAudioEl       = null;
        var _sdrVolume        = 100;
        var _sdrLp            = 3000;
        var _sdrHp            = 0;
        var _sdrCtx           = null;
        var _sdrGainNode      = null;
        var _sdrLpNode        = null;
        var _sdrHpNode        = null;
        var _sdrCurrentFreq   = null;
        var _sdrCurrentLabel  = null;
        var _sdrHoldFreq      = null;
        var _sdrActivateTimer = null;
        var _sdrClearTimer    = null;
        var _sdrPendingClear  = false;  // signal went inactive before activate timer fired
        var _sdrInactiveAt    = 0;      // Date.now() when early signal=false arrived
        var _sdrWatchdog      = null;   // forces clear if signal=false is never received
        const SDR_WATCHDOG_MS = 12000;  // max time UI stays active without a signal update
        // Lag measurement: use buffered.end - currentTime (browser-native, no SSE counter)
        var _sdrLagMs         = 0;    // smoothed lag in ms
        var _sdrTxLagMs       = 0;    // lag captured at freq_change time (badge display only)
        var _sdrLagHistory    = [];   // rolling window for smoothing
        const _SDR_LAG_MAX_MS = 2500;
        const _SDR_LAG_SMOOTH = 6;    // samples (~1.2s at 200ms interval)

        function _updateSdrLagBadge() {
            const el = document.getElementById('sdrLagBadge');
            if (!el) return;
            if (!_sdrAudioEnabled) { el.textContent = 'lag: —'; return; }
            const fcPart  = _sdrTxLagMs > 0 ? '  fc:' + Math.round(_sdrTxLagMs) + 'ms' : '';
            const elState = _sdrAudioEl ? (_sdrAudioEl.paused ? 'paused' : 'playing') + '/rs' + _sdrAudioEl.readyState : 'none';
            el.textContent = 'lag: ' + Math.round(_sdrLagMs) + 'ms' + fcPart + '  ' + elState;
        }

        setInterval(function() {
            if (!_sdrAudioEl || _sdrAudioEl.paused || _sdrAudioEl.currentTime < 1.0) return;
            if (!_sdrAudioEl.buffered || _sdrAudioEl.buffered.length === 0) return;
            const bufEnd = _sdrAudioEl.buffered.end(_sdrAudioEl.buffered.length - 1);
            const raw = Math.max(0, (bufEnd - _sdrAudioEl.currentTime) * 1000);
            if (raw < _SDR_LAG_MAX_MS) {
                _sdrLagHistory.push(raw);
                if (_sdrLagHistory.length > _SDR_LAG_SMOOTH) _sdrLagHistory.shift();
                _sdrLagMs = _sdrLagHistory.reduce(function(a,b){return a+b;},0) / _sdrLagHistory.length;
            }
            _updateSdrLagBadge();
        }, 200);

        function _sdrSetSignalBars(db) {
            const bars = document.querySelectorAll('#sdrSignalBars .sbar');
            const level = db == null ? 0 : Math.max(0, Math.min(8, Math.ceil((db + 40) / 5)));
            bars.forEach((bar, i) => bar.classList.toggle('lit', i < level));
        }

        function _updateSdrDisplay() {
            const freqEl  = document.getElementById('sdrFreqBadge');
            const labelEl = document.getElementById('sdrLabelBadge');
            if (!freqEl || !labelEl) return;
            if (_sdrActive && _sdrCurrentFreq) {
                freqEl.textContent  = _sdrCurrentLabel || _sdrCurrentFreq;
                labelEl.textContent = _sdrCurrentFreq;
            } else if (_sdrHoldFreq) {
                // Show held freq even when signal is inactive
                const heldLabel = (_sdrLastChannelData.channels[_sdrHoldFreq] || {}).label || _sdrHoldFreq;
                freqEl.textContent  = heldLabel + ' 🔒';
                labelEl.textContent = _sdrHoldFreq;
            } else {
                freqEl.textContent  = 'SCANNING';
                labelEl.textContent = '';
            }
            _updateSdrSkipBtn();
            const editBtn = document.getElementById('sdrBarEditBtn');
            if (editBtn) editBtn.style.display = (_sdrCurrentFreq || _sdrHoldFreq) ? '' : 'none';
        }

        function _initSdr() {
            _sdrAudioEl = new Audio();
            _sdrAudioEl.crossOrigin = 'anonymous';
            // Auto-reconnect when the upstream stream closes (e.g. scanner resets between transmissions)
            _sdrAudioEl.addEventListener('ended', function() {
                if (_sdrAudioEnabled) {
                    console.log('[sdr] stream ended — reconnecting');
                    _sdrLagMs = 0; _sdrLagHistory = [];
                    setTimeout(_sdrConnectAudio, 400);
                }
            });
            _sdrAudioEl.addEventListener('error', function() {
                if (_sdrAudioEnabled) {
                    console.log('[sdr] stream error — reconnecting');
                    _sdrLagMs = 0; _sdrLagHistory = [];
                    setTimeout(_sdrConnectAudio, 1000);
                }
            });
            const sv = parseInt(localStorage.getItem('sdrVolume') ?? '100');
            const lv = parseInt(localStorage.getItem('sdrLp')     ?? '3000');
            const hv = parseInt(localStorage.getItem('sdrHp')     ?? '0');
            _sdrVolume = sv; _sdrLp = lv; _sdrHp = hv;
            _updateSdrFilterDisplays();
        }

        function _sdrEnsureCtx() {
            if (_sdrCtx) return;
            _sdrCtx = new (window.AudioContext || window.webkitAudioContext)();
            const src = _sdrCtx.createMediaElementSource(_sdrAudioEl);
            _sdrHpNode = _sdrCtx.createBiquadFilter();
            _sdrHpNode.type = 'highpass';
            _sdrHpNode.frequency.value = _sdrHp > 0 ? _sdrHp : 10;
            _sdrLpNode = _sdrCtx.createBiquadFilter();
            _sdrLpNode.type = 'lowpass';
            _sdrLpNode.frequency.value = _sdrLp;
            _sdrGainNode = _sdrCtx.createGain();
            _sdrGainNode.gain.value = _sdrVolume / 100;
            src.connect(_sdrHpNode);
            _sdrHpNode.connect(_sdrLpNode);
            _sdrLpNode.connect(_sdrGainNode);
            _sdrGainNode.connect(_sdrCtx.destination);
        }

        function sdrToggleAudio() {
            _sdrAudioEnabled = !_sdrAudioEnabled;
            localStorage.setItem('sdrAudioEnabled', _sdrAudioEnabled ? '1' : '0');
            if (_sdrAudioEnabled) {
                _sdrConnectAudio();
            } else {
                _sdrDisconnectAudio();
            }
            _updateSdrAudioBtn();
        }

        function _sdrConnectAudio() {
            if (!_sdrAudioEl) return;
            _sdrEnsureCtx();
            _sdrLagMs = 0; _sdrLagHistory = [];  // reset on new connection
            _sdrAudioEl.src = '/api/sdr/stream';
            if (_sdrCtx && _sdrCtx.state === 'suspended') _sdrCtx.resume();
            _sdrAudioEl.play().catch(() => {});
        }

        function _sdrDisconnectAudio() {
            if (_sdrAudioEl) {
                _sdrAudioEl.pause();
                _sdrAudioEl.src = '';
            }
        }

        function _updateSdrFilterDisplays() {
            const lpLbl  = document.getElementById('sdrLpDisplay');
            const hpLbl  = document.getElementById('sdrHpDisplay');
            const lpSl   = document.getElementById('sdrLpSliderOv');
            const hpSl   = document.getElementById('sdrHpSliderOv');
            const volSl  = document.getElementById('sdrVolSliderOv');
            const volLbl = document.getElementById('sdrVolDisplayOv');
            if (lpLbl)  lpLbl.textContent  = (_sdrLp / 1000).toFixed(1) + ' kHz';
            if (hpLbl)  hpLbl.textContent  = _sdrHp > 0 ? _sdrHp + ' Hz' : 'Off';
            if (lpSl)   lpSl.value   = _sdrLp;
            if (hpSl)   hpSl.value   = _sdrHp;
            if (volSl)  volSl.value  = _sdrVolume;
            if (volLbl) volLbl.textContent = _sdrVolume + '%';
        }

        function sdrSetVolume(val) {
            val = parseInt(val);
            _sdrVolume = val;
            const effective = (_trDucking ? val * TR_DUCK_LEVEL : val) / 100;
            if (_sdrGainNode) _sdrGainNode.gain.value = effective;
            else if (_sdrAudioEl) _sdrAudioEl.volume = effective;
            document.getElementById('sdrVolDisplayOv').textContent = val + '%';
            document.getElementById('sdrVolSliderOv').value = val;
            localStorage.setItem('sdrVolume', val);
        }

        function sdrSetLp(val) {
            val = parseInt(val);
            _sdrLp = val;
            if (_sdrLpNode) _sdrLpNode.frequency.value = val;
            const lbl = document.getElementById('sdrLpDisplay');
            if (lbl) lbl.textContent = (val / 1000).toFixed(1) + ' kHz';
            localStorage.setItem('sdrLp', val);
        }

        function sdrSetHp(val) {
            val = parseInt(val);
            _sdrHp = val;
            if (_sdrHpNode) _sdrHpNode.frequency.value = val > 0 ? val : 10;
            const lbl = document.getElementById('sdrHpDisplay');
            if (lbl) lbl.textContent = val > 0 ? val + ' Hz' : 'Off';
            localStorage.setItem('sdrHp', val);
        }


        function _updateSdrAudioBtn() {
            const streaming = _sdrAudioEnabled && _sdrActive;
            const row = document.getElementById('sdrSection');
            if (row) row.classList.toggle('audio-on', _sdrAudioEnabled);
            ['mobBtnSdrAudio', 'sdrAudioToggleOv'].forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                el.classList.toggle('active', _sdrAudioEnabled);
                el.classList.toggle('streaming', streaming);
            });
            const mob = document.getElementById('mobBtnSdrAudio');
            if (mob) mob.textContent = 'SDR';
            const ov = document.getElementById('sdrAudioToggleOv');
            if (ov) ov.textContent = _sdrAudioEnabled ? '🔊 Enable' : '🔇 Muted';
        }

        function _onSdrState(d) {
            const connected = d.connected !== false;
            const offBadge  = document.getElementById('sdrOfflineBadge');
            if (offBadge) offBadge.style.display = connected ? 'none' : '';
            _sdrCurrentFreq  = connected ? (d.freq  || null) : null;
            _sdrCurrentLabel = connected ? (d.label || null) : null;
            const _sdrWasActive = _sdrActive;
            _sdrActive       = connected ? !!d.active : false;
            _sdrHoldFreq     = connected ? (d.holdFreq || null) : null;
            _sdrSetSignalBars(null);
            document.getElementById('sdrSection').classList.toggle('rx-active', _sdrActive);
            if (_sdrActive && !_sdrWasActive && typeof setVolBarSrc === 'function') setVolBarSrc('sdr');
            _updateSdrDisplay();
            const holdBadge = document.getElementById('sdrHoldBadge');
            if (holdBadge) holdBadge.style.display = d.holdFreq ? '' : 'none';
            const holdBtn = document.getElementById('sdrHoldBtn');
            if (holdBtn) {
                holdBtn.style.background  = d.holdFreq ? '#003a00' : '#1a1a1a';
                holdBtn.style.borderColor = d.holdFreq ? '#00aa00' : '#333';
                holdBtn.style.color       = d.holdFreq ? '#4f4'    : '#777';
            }
            if (d.channels) _renderSdrChannels(d);
        }

        function _onSdrFreqChange(m) {
            _sdrCurrentFreq  = m.freq  || null;
            _sdrCurrentLabel = m.label || m.freq || null;
            _sdrTxLagMs = _sdrLagMs;   // capture lag at channel-change time
            _sdrCancelWatchdog();
            if (_sdrActivateTimer) { clearTimeout(_sdrActivateTimer); _sdrActivateTimer = null; }
            if (_sdrClearTimer)    { clearTimeout(_sdrClearTimer);    _sdrClearTimer    = null; }
            _sdrActive = false;
            _sdrSetSignalBars(null);
            document.getElementById('sdrSection').classList.remove('rx-active');
            _updateSdrDisplay();
            _updateSdrAudioBtn();
        }

        function _sdrArmWatchdog() {
            if (_sdrWatchdog) clearTimeout(_sdrWatchdog);
            _sdrWatchdog = setTimeout(function() {
                _sdrWatchdog = null;
                if (_sdrActivateTimer) { clearTimeout(_sdrActivateTimer); _sdrActivateTimer = null; }
                if (_sdrClearTimer)    { clearTimeout(_sdrClearTimer);    _sdrClearTimer    = null; }
                _sdrPendingClear = false;
                _sdrDoClear();
            }, SDR_WATCHDOG_MS);
        }
        function _sdrCancelWatchdog() {
            if (_sdrWatchdog) { clearTimeout(_sdrWatchdog); _sdrWatchdog = null; }
        }

        function _sdrDoClear() {
            _sdrCancelWatchdog();
            _sdrClearTimer = null;
            _sdrActive = false;
            document.getElementById('sdrSection').classList.remove('rx-active');
            _sdrSetSignalBars(null);
            _updateSdrDisplay();
            _updateSdrAudioBtn();
        }

        function _onSdrSignal(m) {
            const active = !!m.active;
            const db = m.db;
            if (active) {
                if (_sdrClearTimer) { clearTimeout(_sdrClearTimer); _sdrClearTimer = null; }
                _sdrPendingClear = false;
                _sdrArmWatchdog();
                if (_sdrActive) {
                    _sdrSetSignalBars(db);
                    return;
                }
                if (!_sdrActivateTimer) {
                    const lag = _sdrLagMs;
                    _sdrActivateTimer = setTimeout(function() {
                        _sdrActivateTimer = null;
                        _sdrActive = true;
                        document.getElementById('sdrSection').classList.add('rx-active');
                        if (typeof setVolBarSrc === 'function') setVolBarSrc('sdr');
                        _sdrSetSignalBars(db);
                        _updateSdrDisplay();
                        _updateSdrAudioBtn();
                        if (_sdrPendingClear) {
                            // Signal ended before we fired — clear after remaining audio drains
                            _sdrPendingClear = false;
                            const elapsed = Date.now() - _sdrInactiveAt;
                            const remaining = Math.max(50, _sdrLagMs - elapsed);
                            _sdrClearTimer = setTimeout(_sdrDoClear, remaining);
                        }
                    }, lag);
                }
            } else {
                if (_sdrActivateTimer) {
                    // Burst ended before activate timer fired — let it fire so UI shows briefly,
                    // then clear once the remaining audio has drained.
                    _sdrPendingClear = true;
                    _sdrInactiveAt = Date.now();
                    return;
                }
                if (!_sdrActive) return;
                if (_sdrClearTimer) clearTimeout(_sdrClearTimer);
                _sdrClearTimer = setTimeout(_sdrDoClear, _sdrLagMs);
            }
        }

        // -------------------------
        // ---- YSF DECODER ----
        var _ysfAudioEnabled = false;
        var _ysfVolume       = 100;
        var _ysfPlayer       = null;
        var _ysfAudioWs      = null;
        var _ysfAudioWsRetry = null;
        var _ysfActive       = false;
        var _ysfWs           = null;
        var _ysfWsRetry      = null;
        var _ysfLastStatus   = null;

        function _initYsf() {
            _ysfVolume = parseInt(localStorage.getItem('ysfVolume') ?? '100');
            const volSl  = document.getElementById('ysfVolSliderOv');
            const volLbl = document.getElementById('ysfVolDisplayOv');
            if (volSl)  volSl.value = _ysfVolume;
            if (volLbl) volLbl.textContent = _ysfVolume + '%';
        }

        function ysfToggleAudio() {
            _ysfAudioEnabled = !_ysfAudioEnabled;
            localStorage.setItem('ysfAudioEnabled', _ysfAudioEnabled ? '1' : '0');
            if (_ysfAudioEnabled) {
                _ysfConnectAudio();
            } else {
                _ysfDisconnectAudio();
            }
            _updateYsfAudioBtn();
        }

        async function _ysfConnectAudio() {
            if (_ysfPlayer) return;
            _ysfPlayer = new WorkletPlayer(8000);
            try {
                await _ysfPlayer.init();
            } catch(e) {
                _ysfPlayer = null;
                return;
            }
            _ysfPlayer.volume(_ysfVolume / 100);
            _ysfOpenAudioWs();
        }

        function _ysfOpenAudioWs() {
            if (_ysfAudioWsRetry) { clearTimeout(_ysfAudioWsRetry); _ysfAudioWsRetry = null; }
            const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
            const aws = new WebSocket(proto + '//' + location.host + '/ws/ysf-audio');
            aws.binaryType = 'arraybuffer';
            aws.onmessage = function(e) {
                if (_ysfPlayer) _ysfPlayer.feed(new Uint8Array(e.data));
            };
            aws.onclose = function() {
                _ysfAudioWs = null;
                if (_ysfAudioEnabled && _ysfPlayer) {
                    _ysfAudioWsRetry = setTimeout(_ysfOpenAudioWs, 3000);
                }
            };
            aws.onerror = function() { aws.close(); };
            _ysfAudioWs = aws;
        }

        function _ysfDisconnectAudio() {
            if (_ysfAudioWsRetry) { clearTimeout(_ysfAudioWsRetry); _ysfAudioWsRetry = null; }
            if (_ysfAudioWs) { try { _ysfAudioWs.close(); } catch(e) {} _ysfAudioWs = null; }
            if (_ysfPlayer) { _ysfPlayer.stop(); _ysfPlayer = null; }
        }

        function ysfSetVolume(val) {
            val = parseInt(val);
            _ysfVolume = val;
            if (_ysfPlayer) _ysfPlayer.volume((_trDucking ? val * TR_DUCK_LEVEL : val) / 100);
            const lbl = document.getElementById('ysfVolDisplayOv');
            const sl  = document.getElementById('ysfVolSliderOv');
            if (lbl) lbl.textContent = val + '%';
            if (sl)  sl.value = val;
            localStorage.setItem('ysfVolume', val);
        }

        function _updateYsfAudioBtn() {
            const row = document.getElementById('ysfSection');
            if (row) row.classList.toggle('audio-on', _ysfAudioEnabled);
            ['mobBtnYsfAudio', 'ysfAudioToggleOv'].forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                el.classList.toggle('active', _ysfAudioEnabled);
                el.classList.toggle('streaming', _ysfAudioEnabled && _ysfActive);
            });
            const mob = document.getElementById('mobBtnYsfAudio');
            if (mob) mob.textContent = 'YSF';
            const ov = document.getElementById('ysfAudioToggleOv');
            if (ov) ov.textContent = _ysfAudioEnabled ? '🔊 Enable' : '🔇 Muted';
        }

        function _applyYsfState(d) {
            if (!d) return;
            if (!_ysfLastStatus) _ysfLastStatus = {};
            // Merge: don't overwrite existing truthy values with empty strings
            for (const k in d) {
                if (d[k] !== '') _ysfLastStatus[k] = d[k];
            }
            const merged = _ysfLastStatus;
            const row = document.getElementById('ysfStatusRow');
            if (row) {
                if (merged.error) {
                    row.textContent = 'Decoder offline';
                } else {
                    const reflector = merged.reflector || merged.label || '—';
                    const activeSrc = merged.active ? (merged.callsign || merged.source) : null;
                    row.textContent = reflector + (activeSrc ? ' │ ' + activeSrc : '');
                }
            }
            _ysfActive = !!(merged && merged.active);
            _updateYsfAudioBtn();
            _updateYsfPanel(merged.error ? null : merged);
        }

        function _pollYsfStatus() {
            fetch('/api/ysf/status').then(r => r.json()).then(function(d) {
                _applyYsfState(d);
            }).catch(function() {
                const row = document.getElementById('ysfStatusRow');
                if (row) row.textContent = 'Decoder offline';
                _updateYsfPanel(null);
            });
        }

        function _connectYsfWs() {
            if (_ysfWs) { try { _ysfWs.close(); } catch(e) {} }
            const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
            const ws = new WebSocket(proto + '//' + location.host + '/api/ysf/ws');
            _ysfWs = ws;
            ws.onmessage = function(ev) {
                try {
                    const msg = JSON.parse(ev.data);
                    if (msg.event === 'ping') return;
                    if (msg.event === 'state') {
                        _applyYsfState(msg);
                    } else if (msg.event === 'callsign') {
                        _applyYsfState({callsign: msg.callsign});
                    } else if (msg.event === 'error') {
                        _applyYsfState({error: msg.msg});
                    }
                } catch(e) {}
            };
            ws.onclose = function() {
                _ysfWs = null;
                if (_ysfWsRetry) clearTimeout(_ysfWsRetry);
                _ysfWsRetry = setTimeout(_connectYsfWs, 5000);
            };
            ws.onerror = function() { ws.close(); };
        }

        // ---- YSF PANEL + REFLECTOR MODAL ----
        var _ysfFavorites     = [];
        var _ysfAllReflectors = [];
        var _ysfCurrentRef    = '';

        function _initYsfPanel() {
            try { _ysfFavorites = JSON.parse(localStorage.getItem('ysfFavorites') || '[]'); } catch(e) { _ysfFavorites = []; }
            _pollYsfStatus();   // fetch initial full status (reflector name etc.)
            _connectYsfWs();    // then switch to push-based updates
        }

        function _updateYsfPanel(d) {
            // OFFLINE only when the HTTP API itself fails — idle silence is normal
            const offline   = !d || !!d.error;
            const badge     = document.getElementById('ysfOfflineBadge');
            const refBadge  = document.getElementById('ysfReflectorBadge');
            const srcBadge  = document.getElementById('ysfSourceBadge');
            const rxCount   = document.getElementById('ysfRxCount');
            const section   = document.getElementById('ysfSection');
            if (badge)    badge.style.display    = offline ? '' : 'none';
            const _ysfWasActive = section && section.classList.contains('rx-active');
            if (section)  section.classList.toggle('rx-active', !!(d && d.active));
            if (!_ysfWasActive && !!(d && d.active) && typeof setVolBarSrc === 'function') setVolBarSrc('ysf');
            if (refBadge) {
                refBadge.textContent    = (d && (d.reflector || d.label)) || '';
                refBadge.style.display  = (!offline && refBadge.textContent) ? '' : 'none';
            }
            const displaySrc = (d && d.active) ? (d.callsign || d.source || '') : '';
            if (srcBadge) { srcBadge.textContent = displaySrc; srcBadge.style.display = displaySrc ? '' : 'none'; }
            if (rxCount)  rxCount.textContent  = (d && d.rx_count) ? d.rx_count + ' RX' : '';
            _ysfCurrentRef = (d && (d.reflector_id || d.reflector)) || _ysfCurrentRef;
        }

        function openYsfModal() {
            const modal = document.getElementById('ysfModal');
            if (!modal) return;
            modal.style.display = 'flex';
            _renderYsfFavs();
            _loadYsfReflectors();
        }

        function closeYsfModal() {
            const modal = document.getElementById('ysfModal');
            if (modal) modal.style.display = 'none';
        }

        function closeYsfModalIfBackdrop(e) {
            if (e.target === document.getElementById('ysfModal')) closeYsfModal();
        }

        function _loadYsfReflectors() {
            const list = document.getElementById('ysfReflectorList');
            if (list) list.textContent = 'Loading…';
            fetch('/api/ysf/reflectors')
                .then(r => r.json())
                .then(function(data) {
                    if (!Array.isArray(data)) {
                        if (list) list.textContent = 'Error: ' + (data.error || 'Unknown');
                        return;
                    }
                    _ysfAllReflectors = data;
                    _renderYsfList();
                    _renderYsfFavs();
                })
                .catch(function() {
                    if (list) list.textContent = 'Failed to load reflector list.';
                });
        }

        function _renderYsfList() {
            const list = document.getElementById('ysfReflectorList');
            if (!list) return;
            const q = (document.getElementById('ysfSearchBox')?.value || '').toLowerCase();
            const filtered = q
                ? _ysfAllReflectors.filter(r => (r.name||r.id||'').toLowerCase().includes(q) || (r.desc||'').toLowerCase().includes(q))
                : _ysfAllReflectors;
            list.innerHTML = filtered.slice(0, 300).map(function(r) {
                const key       = r.id || r.name;
                const label     = r.name || r.id;
                const isFav     = _ysfFavorites.includes(key);
                const isCurrent = key === _ysfCurrentRef;
                return '<div style="display:flex;align-items:center;gap:6px;padding:5px 0;border-bottom:1px solid #1e1e1e;">' +
                    '<button onclick="ysfStarReflector(' + escHtml(JSON.stringify(key)) + ')" title="Favorite"' +
                    ' style="background:none;border:none;color:' + (isFav ? '#fc0' : '#444') + ';font-size:15px;cursor:pointer;flex-shrink:0;padding:0;">&#9733;</button>' +
                    '<div style="flex:1;min-width:0;">' +
                    '<div style="font-weight:bold;color:' + (isCurrent ? '#c8f' : '#ddd') + ';">' + escHtml(label) + '</div>' +
                    '<div style="font-size:10px;color:#666;">' + escHtml(r.desc||'') + '</div>' +
                    '</div>' +
                    '<button onclick="ysfConnectReflector(' + escHtml(JSON.stringify(key)) + ',' + escHtml(JSON.stringify(label)) + ')"' +
                    ' style="background:' + (isCurrent ? '#1a003a' : '#1a1a1a') + ';border:1px solid ' + (isCurrent ? '#8040c0' : '#333') + ';' +
                    'color:' + (isCurrent ? '#c8f' : '#aaa') + ';border-radius:3px;padding:2px 9px;font-size:10px;cursor:pointer;flex-shrink:0;">' +
                    (isCurrent ? 'Connected' : 'Connect') + '</button>' +
                    '</div>';
            }).join('');
        }

        function _renderYsfFavs() {
            const sec  = document.getElementById('ysfFavSection');
            const list = document.getElementById('ysfFavList');
            if (!sec || !list) return;
            if (_ysfFavorites.length === 0) { sec.style.display = 'none'; return; }
            sec.style.display = '';
            list.innerHTML = _ysfFavorites.map(function(id) {
                const r     = _ysfAllReflectors.find(x => (x.id||x.name) === id);
                const label = r ? (r.name || r.id) : id;
                return '<button onclick="ysfConnectReflector(' + escHtml(JSON.stringify(id)) + ',' + escHtml(JSON.stringify(label)) + ')"' +
                    ' style="background:#1a0a2a;border:1px solid #6030a0;color:#c8f;border-radius:4px;' +
                    'padding:2px 9px;font-size:11px;cursor:pointer;">' + escHtml(label) + '</button>';
            }).join('');
        }

        function ysfStarReflector(name) {
            const idx = _ysfFavorites.indexOf(name);
            if (idx >= 0) _ysfFavorites.splice(idx, 1); else _ysfFavorites.push(name);
            try { localStorage.setItem('ysfFavorites', JSON.stringify(_ysfFavorites)); } catch(e) {}
            _renderYsfFavs();
            _renderYsfList();
        }

        function _ysfSetStatus(msg, ok) {
            const el = document.getElementById('ysfConnectStatus');
            if (!el) return;
            el.style.display   = msg ? '' : 'none';
            el.style.background = ok ? '#0a2a0a' : '#2a0a0a';
            el.style.border     = '1px solid ' + (ok ? '#1a6a1a' : '#6a1a1a');
            el.style.color      = ok ? '#6f6' : '#f88';
            el.textContent      = msg;
        }

        function ysfConnectReflector(id, label) {
            const display = label || id;
            _ysfSetStatus('Connecting to ' + display + '…', true);
            setTimeout(closeYsfModal, 2500);
            // Pass address/port from local list so backend doesn't need a warm cache
            const rEntry = _ysfAllReflectors.find(function(x) { return (x.id||x.name) === id; });
            const body = {name: id, label: display};
            if (rEntry) { body.address = rEntry.ip; body.port = rEntry.port; }
            fetch('/api/ysf/connect', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-Api-Key': API_KEY},
                body: JSON.stringify(body)
            }).then(function(r) {
                return r.json().then(function(d) { return {status: r.status, data: d}; });
            }).then(function(res) {
                const d = res.data;
                if (d.ok) {
                    _ysfCurrentRef = id;                    // designator for list highlight
                    const humanName = d.display || display; // friendly name for badges
                    // Persist into _ysfLastStatus so WS events don't revert the badge
                    if (!_ysfLastStatus) _ysfLastStatus = {};
                    _ysfLastStatus.reflector    = humanName;
                    _ysfLastStatus.reflector_id = id;
                    const refBadge = document.getElementById('ysfReflectorBadge');
                    if (refBadge) { refBadge.textContent = humanName; refBadge.style.display = humanName ? '' : 'none'; }
                    const row = document.getElementById('ysfStatusRow');
                    if (row) row.textContent = humanName;
                    _ysfSetStatus('Connected to ' + humanName + '. Gateway restarting…', true);
                    _renderYsfList();
                    _renderYsfFavs();
                    setTimeout(function() { _ysfSetStatus('', true); }, 6000);
                } else {
                    _ysfSetStatus('Error: ' + (d.message || 'Unknown error'), false);
                }
            }).catch(function(e) {
                _ysfSetStatus('Request failed: ' + e, false);
            });
        }

        function _sdrMergeChannels(m) {
            // The scanner sends separate dicts; merge them into per-channel objects.
            const labels = m.channels        || {};
            const csq    = m.channelSquelch  || {};
            const cgain  = m.channelGain     || {};
            const cpl    = m.channelPL       || {};
            const cbank  = m.channelBank     || {};
            const cmod   = m.channelModulation || {};
            const cbw    = m.channelBandwidth  || {};
            const chpf   = m.channelHpFilter   || {};
            const merged = {};
            Object.keys(labels).forEach(f => {
                const lbl = labels[f];
                const entry = {label: typeof lbl === 'string' ? lbl : (lbl && lbl.label ? lbl.label : f)};
                if (f in csq)   entry.squelch_rms = csq[f];
                if (f in cgain) entry.gain        = cgain[f];
                if (cpl[f])     entry.pl          = cpl[f];
                if (cbank[f])   entry.bank        = cbank[f];
                if (cmod[f])    entry.modulation  = cmod[f];
                if (cbw[f])     entry.bandwidth   = cbw[f];
                if (chpf[f])    entry.hp_filter   = chpf[f];
                merged[f] = entry;
            });
            return {
                channels: merged,
                skipped:  m.skipped  || [],
                holdFreq: m.holdFreq || null,
                banks:    m.banks    || {},
            };
        }

        function _onSdrChannelsUpdate(m) {
            const holdBadge = document.getElementById('sdrHoldBadge');
            if (holdBadge) holdBadge.style.display = m.holdFreq ? '' : 'none';
            const holdBtn = document.getElementById('sdrHoldBtn');
            if (holdBtn) {
                holdBtn.style.background  = m.holdFreq ? '#003a00' : '#1a1a1a';
                holdBtn.style.borderColor = m.holdFreq ? '#00aa00' : '#333';
                holdBtn.style.color       = m.holdFreq ? '#4f4'    : '#777';
            }
            if (m.event === 'sdr_hold_update') {
                // hold_update only carries holdFreq — patch cache and re-render
                _sdrHoldFreq = m.holdFreq || null;
                _sdrLastChannelData.holdFreq = _sdrHoldFreq;
                _updateSdrDisplay();
                _renderSdrChannels(_sdrLastChannelData);
            } else {
                _renderSdrChannels(_sdrMergeChannels(m));
            }
        }

        var _sdrEditFreq = null;
        var _sdrLastChannelData = {channels:{}, skipped:[], holdFreq:null, banks:{}};

        var _SDR_MODE_LABELS = {'':'FM (default)', 'fm':'FM Land Mobile', 'nfm':'NFM', 'am':'AM'};
        var _SDR_MODE_OPTS = [
            ['', 'FM (default)'],
            ['fm', 'FM — Land Mobile (±5 kHz)'],
            ['nfm', 'NFM — Narrow FM (±2.5 kHz)'],
            ['am', 'AM'],
        ];
        var _SDR_BW_OPTS = [
            ['', 'Auto'],
            ['6.25', '6.25 kHz'],
            ['8.33', '8.33 kHz'],
            ['12.5', '12.5 kHz'],
            ['25', '25 kHz'],
            ['30', '30 kHz'],
        ];

        function _sdrModeSelect(id, val) {
            return '<select id="' + id + '" style="width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;">'
                + _SDR_MODE_OPTS.map(o => '<option value="' + o[0] + '"' + (o[0]===val?' selected':'') + '>' + o[1] + '</option>').join('')
                + '</select>';
        }
        function _sdrBwSelect(id, val) {
            const sval = val != null ? String(val) : '';
            return '<select id="' + id + '" style="width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;">'
                + _SDR_BW_OPTS.map(o => '<option value="' + o[0] + '"' + (o[0]===sval?' selected':'') + '>' + o[1] + '</option>').join('')
                + '</select>';
        }

        function _renderSdrBanks(banks) {
            const panel = document.getElementById('sdrBankPanel');
            const btns  = document.getElementById('sdrBankBtns');
            if (!panel || !btns) return;
            const names = Object.keys(banks || {});
            const show  = names.length > 1 || (names.length === 1 && names[0] !== 'Default');
            panel.style.display = show ? '' : 'none';
            btns.innerHTML = '';
            names.sort().forEach(b => {
                const on = banks[b] !== false;
                const btn = document.createElement('button');
                btn.textContent = b;
                btn.style.cssText = 'font-size:10px;padding:2px 9px;border-radius:3px;cursor:pointer;'
                    + (on ? 'background:#002800;border:1px solid #00aa00;color:#4f4;'
                          : 'background:#1a1a1a;border:1px solid #333;color:#555;');
                btn.addEventListener('click', function() { sdrToggleBank(b, !on); });
                btns.appendChild(btn);
            });
        }

        function sdrToggleBank(bank, enabled) {
            fetch('/api/sdr/bank', {method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({bank, enabled})});
        }

        function _renderSdrChannels(d) {
            _sdrLastChannelData = d;
            _updateSdrSkipBtn();
            _renderSdrBanks(d.banks || {});
            const el = document.getElementById('sdrChannelList');
            if (!el) return;
            const channels = d.channels || {};
            const skipped  = new Set(d.skipped  || []);
            const holdFreq = d.holdFreq || null;
            const freqs = Object.keys(channels).sort((a,b) => parseFloat(a)-parseFloat(b));
            if (!freqs.length) { el.innerHTML = '<div style="color:#666;padding:8px;">No channels configured</div>'; return; }
            el.innerHTML = freqs.map(f => {
                const ch    = channels[f];
                const isObj = typeof ch === 'object' && ch !== null;
                const label = isObj ? (ch.label || f) : (ch || f);
                const sqRms = isObj && ch.squelch_rms != null ? ch.squelch_rms : '';
                const gain  = isObj && ch.gain        != null ? ch.gain        : '';
                const pl    = isObj && ch.pl          != null ? ch.pl          : '';
                const bank  = isObj && ch.bank        ? ch.bank : '';
                const mod   = isObj && ch.modulation  ? ch.modulation : '';
                const bw    = isObj && ch.bandwidth   != null ? String(ch.bandwidth) : '';
                const hpf   = isObj && ch.hp_filter   != null ? ch.hp_filter : '';
                const skp   = skipped.has(f);
                const held  = holdFreq === f;
                const editing = _sdrEditFreq === f;
                const rowBg = held ? '#001a00' : (skp ? '#1a1000' : 'transparent');
                const ef = escHtml(f);
                if (editing) return `
                    <div style="padding:8px 4px;border-bottom:1px solid #2a2a2a;background:#1a1a2a;border-radius:4px;">
                        <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px;">
                            <span style="font-size:12px;font-weight:bold;color:#7af;min-width:80px;">${ef}</span>
                            <span style="font-size:10px;color:#555;">Editing</span>
                        </div>
                        <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:8px;">
                            <label style="font-size:10px;color:#777;">Label
                                <input id="sdrELabel_${ef}" value="${escHtml(String(label))}"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                            <label style="font-size:10px;color:#777;">Bank
                                <input id="sdrEBank_${ef}" value="${escHtml(bank)}" placeholder="e.g. Police"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                            <label style="font-size:10px;color:#777;">Mode<div style="margin-top:2px;">${_sdrModeSelect('sdrEMode_'+ef, mod)}</div></label>
                            <label style="font-size:10px;color:#777;">Channel Width<div style="margin-top:2px;">${_sdrBwSelect('sdrEBw_'+ef, bw)}</div></label>
                            <label style="font-size:10px;color:#777;">CTCSS / PL Tone (Hz)
                                <input id="sdrEPl_${ef}" value="${escHtml(String(pl))}" placeholder="blank = off" type="number" step="0.1" min="0"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                            <label style="font-size:10px;color:#777;">Sub-audio Filter (Hz)
                                <input id="sdrEHpf_${ef}" value="${escHtml(String(hpf))}" placeholder="blank = off" type="number" step="0.1" min="0" max="1000"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                            <label style="font-size:10px;color:#777;">Squelch RMS
                                <input id="sdrESq_${ef}" value="${escHtml(String(sqRms))}" placeholder="default" type="number" step="0.001" min="0" max="1"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                            <label style="font-size:10px;color:#777;">Gain (dB or auto)
                                <input id="sdrEGain_${ef}" value="${escHtml(String(gain))}" placeholder="auto"
                                    style="display:block;width:100%;background:#111;border:1px solid #444;color:#ccc;border-radius:3px;padding:3px 5px;font-size:11px;box-sizing:border-box;margin-top:2px;"></label>
                        </div>
                        <div style="display:flex;gap:6px;">
                            <button onclick="sdrSaveChannel('${ef}')"
                                    style="font-size:11px;padding:3px 12px;background:#003a00;border:1px solid #00aa00;color:#4f4;border-radius:3px;cursor:pointer;">Save</button>
                            <button onclick="sdrCancelEdit()"
                                    style="font-size:11px;padding:3px 12px;background:#1a1a1a;border:1px solid #333;color:#777;border-radius:3px;cursor:pointer;">Cancel</button>
                            <button onclick="sdrDeleteChannel('${ef}')"
                                    style="font-size:11px;padding:3px 12px;background:#3a0000;border:1px solid #aa0000;color:#f44;border-radius:3px;cursor:pointer;margin-left:auto;">Delete</button>
                        </div>
                    </div>`;
                const badges = [
                    bank ? '<span style="font-size:9px;color:#5a8aaa;background:#0a1824;border:1px solid #1a3040;border-radius:2px;padding:1px 4px;">' + escHtml(bank) + '</span>' : '',
                    mod  ? '<span style="font-size:9px;color:#a87;padding:0 2px;">' + escHtml(_SDR_MODE_LABELS[mod]||mod) + '</span>' : '',
                    bw   ? '<span style="font-size:9px;color:#778;padding:0 2px;">' + escHtml(bw) + ' kHz</span>' : '',
                    pl   ? '<span style="font-size:9px;color:#a7f;padding:0 2px;">PL ' + escHtml(String(pl)) + '</span>' : '',
                ].filter(Boolean).join('');
                return `
                    <div style="display:flex;align-items:center;gap:6px;padding:6px 4px;border-bottom:1px solid #2a2a2a;background:${rowBg};cursor:pointer;"
                         onclick="if(!event.target.closest('button')){sdrTuneAndHold('${ef}');}">
                        <span style="font-size:12px;font-weight:bold;color:${held?'#4f4':'#ccc'};min-width:80px;">${ef}</span>
                        <div style="flex:1;min-width:0;">
                            <div style="font-size:12px;color:${skp?'#555':'#aaa'};text-decoration:${skp?'line-through':'none'};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escHtml(String(label))}</div>
                            ${badges ? '<div style="display:flex;flex-wrap:wrap;gap:3px;margin-top:2px;">' + badges + '</div>' : ''}
                        </div>
                        <button onclick="sdrSkipChannel('${ef}')"
                                style="font-size:10px;padding:2px 7px;background:${skp?'#2a1000':'#1a1a1a'};border:1px solid ${skp?'#663300':'#333'};color:${skp?'#f84':'#777'};border-radius:3px;cursor:pointer;flex-shrink:0;"
                                title="${skp?'Include in scan':'Skip frequency'}">${skp?'▶':'⊘'}</button>
                        <button onclick="sdrHoldFreq('${ef}')"
                                style="font-size:10px;padding:2px 7px;background:${held?'#003a00':'#1a1a1a'};border:1px solid ${held?'#00aa00':'#333'};color:${held?'#4f4':'#777'};border-radius:3px;cursor:pointer;flex-shrink:0;"
                                title="${held?'Release hold':'Hold this frequency'}">${held?'🔓':'🔒'}</button>
                        <button onclick="sdrEditChannel('${ef}')"
                                style="font-size:10px;padding:2px 7px;background:#1a1a2a;border:1px solid #334;color:#7af;border-radius:3px;cursor:pointer;flex-shrink:0;" title="Edit">✎</button>
                    </div>`;
            }).join('');
        }

        function sdrEditChannel(f) { _sdrEditFreq = f; _renderSdrChannels(_sdrLastChannelData); }
        function sdrCancelEdit()   { _sdrEditFreq = null; _renderSdrChannels(_sdrLastChannelData); }

        function sdrSaveChannel(f) {
            const ef = f;
            const label  = document.getElementById('sdrELabel_' + ef)?.value.trim();
            const bank   = document.getElementById('sdrEBank_'  + ef)?.value.trim();
            const mod    = document.getElementById('sdrEMode_'  + ef)?.value;
            const bw     = document.getElementById('sdrEBw_'    + ef)?.value;
            const pl     = document.getElementById('sdrEPl_'    + ef)?.value.trim();
            const hpf    = document.getElementById('sdrEHpf_'   + ef)?.value.trim();
            const sqRms  = document.getElementById('sdrESq_'    + ef)?.value.trim();
            const gain   = document.getElementById('sdrEGain_'  + ef)?.value.trim();
            const body = {freq: f};
            if (label)       body.label       = label;
            if (bank != null) body.bank        = bank;
            if (mod  != null) body.modulation  = mod;
            if (bw)           body.bandwidth   = parseFloat(bw);
            if (pl)           body.pl          = parseFloat(pl);  else body.pl = 0;
            if (hpf)          body.hp_filter   = parseFloat(hpf); else body.hp_filter = 0;
            if (sqRms)        body.squelch_rms = parseFloat(sqRms);
            if (gain)         body.gain        = gain;
            fetch('/api/sdr/channel', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)})
                .then(() => { _sdrEditFreq = null; });
        }

        function sdrDeleteChannel(f) {
            if (!confirm('Delete channel ' + f + '?')) return;
            fetch('/api/sdr/channel/' + encodeURIComponent(f), {method:'DELETE'})
                .then(() => { _sdrEditFreq = null; });
        }

        function sdrShowAddForm() {
            const el = document.getElementById('sdrAddForm');
            if (el) el.style.display = el.style.display === 'none' ? 'block' : 'none';
        }
        function sdrHideAddForm() {
            const el = document.getElementById('sdrAddForm');
            if (el) el.style.display = 'none';
        }

        function sdrAddChannel() {
            const freq  = document.getElementById('sdrAddFreq')?.value.trim();
            const label = document.getElementById('sdrAddLabel')?.value.trim();
            const bank  = document.getElementById('sdrAddBank')?.value.trim();
            const mod   = document.getElementById('sdrAddMode')?.value;
            const bw    = document.getElementById('sdrAddBW')?.value;
            const pl    = document.getElementById('sdrAddPL')?.value.trim();
            const hpf   = document.getElementById('sdrAddHPF')?.value.trim();
            const sqRms = document.getElementById('sdrAddSq')?.value.trim();
            const gain  = document.getElementById('sdrAddGain')?.value.trim();
            if (!freq) { alert('Frequency is required'); return; }
            const body = {freq};
            if (label) body.label       = label;
            if (bank)  body.bank        = bank;
            if (mod)   body.modulation  = mod;
            if (bw)    body.bandwidth   = parseFloat(bw);
            if (pl)    body.pl          = parseFloat(pl);
            if (hpf)   body.hp_filter   = parseFloat(hpf);
            if (sqRms) body.squelch_rms = parseFloat(sqRms);
            if (gain)  body.gain        = gain;
            fetch('/api/sdr/channel', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)})
                .then(r => {
                    if (r.ok) {
                        ['sdrAddFreq','sdrAddLabel','sdrAddBank','sdrAddSq','sdrAddGain','sdrAddPL','sdrAddHPF'].forEach(id => {
                            const el = document.getElementById(id);
                            if (el) el.value = '';
                        });
                        const mEl = document.getElementById('sdrAddMode');
                        if (mEl) mEl.value = '';
                        const bEl = document.getElementById('sdrAddBW');
                        if (bEl) bEl.value = '';
                        sdrHideAddForm();
                    }
                });
        }

        function sdrSkip()    { fetch('/api/sdr/resume', {method:'POST'}); }
        function sdrBarSkipToggle() {
            const f = _sdrCurrentFreq || _sdrHoldFreq;
            if (!f) return;
            sdrSkipChannel(f);
        }
        function _updateSdrSkipBtn() {
            const btn = document.getElementById('sdrSkipBtn');
            if (!btn) return;
            const f = _sdrCurrentFreq || _sdrHoldFreq;
            const skipped = f && (_sdrLastChannelData.skipped || []).includes(f);
            btn.style.background   = skipped ? '#2a1000' : '#1a1a1a';
            btn.style.borderColor  = skipped ? '#663300' : '#333';
            btn.style.color        = skipped ? '#f84'    : '#777';
            btn.title = skipped ? 'Unskip current frequency' : 'Skip current frequency';
        }
        function sdrHoldToggle() {
            // Scanner toggles hold when sent the same freq — send held freq to release, current freq to hold
            const target = _sdrHoldFreq || _sdrCurrentFreq;
            if (!target) return;
            fetch('/api/sdr/hold', {method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({freq: target})});
        }
        function sdrSkipChannel(f) { fetch('/api/sdr/skip', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({freq:f})}); }
        function sdrHoldFreq(f) {
            // Sending the same freq toggles hold off; sending a different freq switches hold
            fetch('/api/sdr/hold', {method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({freq: f})});
        }
        async function sdrTuneAndHold(f) {
            // If already held on a different freq, release it first, then hold the target.
            // The scanner toggles hold: same freq = release, different freq = hold.
            if (_sdrHoldFreq && _sdrHoldFreq !== f) {
                await fetch('/api/sdr/hold', {method:'POST', headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({freq: _sdrHoldFreq})});
            }
            if (_sdrHoldFreq !== f) {
                await fetch('/api/sdr/hold', {method:'POST', headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({freq: f})});
            }
        }
        function sdrBarEditCurrent() {
            const f = _sdrCurrentFreq || _sdrHoldFreq;
            if (!f) return;
            openSdrModal();
            // Wait for modal to render then trigger inline edit
            setTimeout(function() { sdrEditChannel(f); }, 50);
        }
        var _sdrModalInterval = null;
        function _syncSdrModalControls() {
            var freqEl    = document.getElementById('sdrFreqBadge');
            var labelEl   = document.getElementById('sdrLabelBadge');
            var holdBadge = document.getElementById('sdrHoldBadge');
            var skipBtn   = document.getElementById('sdrSkipBtn');
            var holdBtn   = document.getElementById('sdrHoldBtn');
            var editBtn   = document.getElementById('sdrBarEditBtn');
            var mFreq     = document.getElementById('sdrModalFreq');
            var mLabel    = document.getElementById('sdrModalLabel');
            var mHold     = document.getElementById('sdrModalHoldBadge');
            var mSkip     = document.getElementById('sdrModalSkipBtn');
            var mHoldBtn  = document.getElementById('sdrModalHoldBtn');
            var mEdit     = document.getElementById('sdrModalEditBtn');
            if (mFreq  && freqEl)    mFreq.textContent   = freqEl.textContent || '--';
            if (mLabel && labelEl)   mLabel.textContent  = labelEl.textContent;
            if (mHold  && holdBadge) mHold.style.display = holdBadge.style.display;
            if (mSkip  && skipBtn) {
                mSkip.style.background  = skipBtn.style.background;
                mSkip.style.borderColor = skipBtn.style.borderColor;
                mSkip.style.color       = skipBtn.style.color;
            }
            if (mHoldBtn && holdBtn) {
                mHoldBtn.style.background  = holdBtn.style.background;
                mHoldBtn.style.borderColor = holdBtn.style.borderColor;
            }
            if (mEdit && editBtn) mEdit.style.display = editBtn.style.display;
        }
        function openSdrModal() {
            document.getElementById('sdrModal').style.display = 'flex';
            fetch('/api/sdr/state').then(r => r.json()).then(d => _renderSdrChannels(d)).catch(() => {});
            _syncSdrModalControls();
            _sdrModalInterval = setInterval(_syncSdrModalControls, 500);
        }
        function closeSdrModal() {
            document.getElementById('sdrModal').style.display = 'none';
            if (_sdrModalInterval) { clearInterval(_sdrModalInterval); _sdrModalInterval = null; }
        }
        function closeSdrModalIfBackdrop(e) { if (e.target===document.getElementById('sdrModal')) closeSdrModal(); }

        // ---- Wake Lock ----
        var _wakeLock = null;
        (function _initWakeLock() {
            const btn = document.getElementById('wakeLockBtn');
            if (!('wakeLock' in navigator) || !btn) return;
            btn.style.display = '';  // only show when supported
            document.addEventListener('visibilitychange', async () => {
                if (_wakeLock && document.visibilityState === 'visible') {
                    try { _wakeLock = await navigator.wakeLock.request('screen'); }
                    catch(e) {}
                }
            });
        })();

        async function toggleWakeLock() {
            const btn = document.getElementById('wakeLockBtn');
            if (_wakeLock) {
                await _wakeLock.release();
                _wakeLock = null;
                btn.style.background = '#1a1a1a';
                btn.style.borderColor = '#333';
                btn.style.color = '#666';
                btn.title = 'Keep screen awake';
            } else {
                try {
                    _wakeLock = await navigator.wakeLock.request('screen');
                    btn.style.background = '#003a00';
                    btn.style.borderColor = '#00aa00';
                    btn.style.color = '#4f4';
                    btn.title = 'Screen wake lock active — tap to release';
                } catch(e) {}
            }
        }

        // DISPATCH LOG
        // -------------------------
        function timestamp() {
            return new Date().toLocaleTimeString('en-US', {hour12: false});
        }

        function log(msg, type='info') {
            const div  = document.getElementById('dispatchLog');
            const line = document.createElement('div');
            line.className   = 'log-' + type;
            line.textContent = timestamp() + ' ' + msg;
            div.appendChild(line);
            div.scrollTop = div.scrollHeight;
        }

        // -------------------------
        // CONTROLS
        // -------------------------
        const API_KEY = '{{ api_key }}';

        function setButtons(disabled) {
            ['btnTGIF','btnBM'].forEach(id => {
                const el = document.getElementById(id);
                if (el) el.disabled = disabled;
            });
        }

        async function action(endpoint, msg) {
            log(msg);
            _showTuneStatus(msg, true);
            setButtons(true);
            try {
                const res  = await fetch(endpoint, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Api-Key': API_KEY},
                    body: '{}'
                });
                const data = await res.json();
                log(data.message, data.ok ? 'ok' : 'error');
                _showTuneStatus(data.message, data.ok);
            } catch(e) {
                log('Failed: ' + e, 'error');
                _showTuneStatus('Failed: ' + e, false);
            } finally {
                setButtons(false);
                pollStatus();
            }
        }

        var _tuneStatusTimer = null;
        function _showTuneStatus(msg, ok) {
            const el = document.getElementById('tuneStatus');
            if (!el) return;
            el.textContent = msg;
            el.style.color = ok ? 'lime' : 'tomato';
            clearTimeout(_tuneStatusTimer);
            _tuneStatusTimer = setTimeout(function() { el.textContent = ''; el.style.color = '#aaa'; }, 6000);
        }

        function tuneTG() {
            const tg = document.getElementById('tgInput').value.trim();
            if (!tg) { _showTuneStatus('No talkgroup entered', false); return; }
            _showTuneStatus('Tuning to TG ' + tg + '…', true);
            log('Tuning to TG ' + tg + '...');
            fetch('/api/tune', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({tg})
            })
            .then(r => r.json())
            .then(d => { _showTuneStatus(d.message, d.ok); log(d.message, d.ok ? 'ok' : 'error'); pollStatus(); })
            .catch(e => { _showTuneStatus('Tune failed: ' + e, false); log('Tune failed: ' + e, 'error'); });
        }

        function tuneFromLastHeard(tg) {
            closeLastHeardModal();
            document.getElementById('tgInput').value = tg;
            tuneTG();
        }

        // -------------------------
        // QUICK TUNE
        // -------------------------
        var currentMode = 'TGIF';

        function openQuickTuneModal() {
            document.getElementById('quickTuneModal').style.display = 'flex';
            loadQuickTune();
        }
        function closeQuickTuneModal() {
            document.getElementById('quickTuneModal').style.display = 'none';
        }
        function closeQuickTuneModalIfBackdrop(e) {
            if (e.target === document.getElementById('quickTuneModal')) closeQuickTuneModal();
        }

        async function loadQuickTune() {
            try {
                const [fr, hr] = await Promise.all([
                    fetch('/api/favorites'), fetch('/api/tune_history')
                ]);
                const favs = await fr.json();
                const hist = await hr.json();
                renderFavs('TGIF', favs.TGIF || []);
                renderFavs('BM',   favs.BM   || []);
                renderHistory(hist);
            } catch(e) { log('Quick tune error: ' + e, 'error'); }
        }

        function renderFavs(network, list) {
            const el = document.getElementById('favs' + network);
            if (!list.length) {
                el.innerHTML = '<div class="qt-empty">None saved</div>';
                return;
            }
            el.innerHTML = list.map(f => {
                const label = f.tg + (f.name ? ' · ' + f.name : '');
                return `<div class="fav-entry">
                    <button class="btn-fav-tune" onclick="quickTune('${f.tg}')" title="${label}">${label}</button>
                    <button class="btn-fav-del"  onclick="removeFav('${network}','${f.tg}')">&#10005;</button>
                </div>`;
            }).join('');
        }

        function renderHistory(list) {
            const el = document.getElementById('tuneHistory');
            if (!list.length) {
                el.innerHTML = '<div class="qt-empty">No history yet</div>';
                return;
            }
            el.innerHTML = list.map(h => {
                const label = h.tg + (h.name ? ' · ' + h.name : '');
                return `<div class="fav-entry">
                    <button class="btn-fav-tune" onclick="quickTune('${h.tg}')" title="${label}">
                        <span class="qt-hist-net">${h.network}</span>${label}
                    </button>
                </div>`;
            }).join('');
        }

        function quickTune(tg) {
            document.getElementById('tgInput').value = tg;
            tuneTG();
            closeQuickTuneModal();
        }

        async function saveFavorite() {
            const tg = document.getElementById('tgInput').value.trim();
            if (!tg) { log('Enter a talkgroup first', 'error'); return; }
            const network = currentMode === 'BrandMeister' ? 'BM' : 'TGIF';
            try {
                const res  = await fetch('/api/favorites', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({tg, network})
                });
                const data = await res.json();
                log(data.message, data.ok ? 'ok' : 'warn');
                const open = document.getElementById('quickTuneModal').style.display === 'flex';
                if (open) loadQuickTune();
                if (document.getElementById('dmrModal').style.display === 'flex') loadDmrFavs();
            } catch(e) { log('Save favorite failed: ' + e, 'error'); }
        }

        async function removeFav(network, tg) {
            try {
                const res  = await fetch('/api/favorites/' + network + '/' + tg, {method: 'DELETE'});
                const data = await res.json();
                log(data.message, data.ok ? 'ok' : 'error');
                const open = document.getElementById('quickTuneModal').style.display === 'flex';
                if (open) loadQuickTune();
            } catch(e) { log('Remove favorite failed: ' + e, 'error'); }
        }

        // -------------------------
        // STATUS POLLING
        // -------------------------
        var tgInputPopulated = false;

        async function pollStatus() {
            try {
                const res = await fetch('/api/status');
                const d   = await res.json();

                currentMode = d.mode;
                const modeEl = document.getElementById('modeValue');
                modeEl.textContent = d.mode === 'BrandMeister' ? 'BM' : (d.mode || '--');
                modeEl.className   = 'mode-badge ' + (
                    d.mode === 'TGIF'         ? 'badge-tgif' :
                    d.mode === 'BrandMeister' ? 'badge-bm'   : 'badge-unknown'
                );


                // Keep header color and pulse in sync with poll — SSE is real-time but
                // can miss events on reconnect; the poll corrects any drift.
                const dmrRx = d.conn_state === 'rx';
                document.getElementById('dmrSection').classList.toggle('active', dmrRx);
                document.getElementById('dmrSection').classList.toggle('rx-active', dmrRx);
                // Reset TG tracking when DMR goes offline so next connect fires the toast.
                if (d.conn_state === 'offline') { _activeDmrTg = null; _activeDmrTgName = null; }

                document.getElementById('tgValue').textContent     = d.tg              || '--';
                document.getElementById('tgValueName').textContent = d.tg_name         || '';
                document.getElementById('tgName').textContent      = d.tg_name         || '';
                document.getElementById('connectedSince').textContent   = d.connected_since || '--';
                const dmrBtn = document.getElementById('btnMonitor');
                const dmrRxAndMonitoring = d.conn_state === 'rx' && dmrBtn.classList.contains('active');
                ['btnMonitor', 'mobBtnDmrMonitor'].forEach(id => {
                    const el = document.getElementById(id);
                    if (el) el.classList.toggle('streaming', dmrRxAndMonitoring && el.classList.contains('active'));
                });

                if (!tgInputPopulated && d.last_tg) {
                    document.getElementById('tgInput').value = d.last_tg;
                    tgInputPopulated = true;
                }

                // STFU / MMDVM — mode-aware with actual-connection check.
                // dot-warn/ERR when the service is running but ABInfo shows it's wired
                // to the wrong server (e.g. MMDVM running but AB still on BM port).
                (function() {
                    const onBM   = d.mode === 'BrandMeister';
                    const onTGIF = d.mode === 'TGIF';
                    [['stfu', onBM, 'BM'], ['mmdvm', onTGIF, 'TGIF']].forEach(function(tuple) {
                        const key = tuple[0], isActive = tuple[1], expectedNet = tuple[2];
                        const running = d['svc_' + key] === 'RUNNING';
                        const dot = document.getElementById('dot_' + key);
                        const lbl = document.getElementById('svc_' + key);
                        if (running) {
                            const wrongServer = isActive
                                && d.ab_actual_network !== 'unknown'
                                && d.ab_actual_network !== expectedNet;
                            dot.className = wrongServer ? 'svc-dot dot-warn' : 'svc-dot dot-on';
                            lbl.textContent = wrongServer ? 'ERR' : 'RUN';
                            lbl.className   = wrongServer ? 'stat-val svc-text-warn' : 'stat-val svc-text-on';
                        } else if (isActive) {
                            dot.className = 'svc-dot dot-off';
                            lbl.textContent = 'STOP';
                            lbl.className = 'stat-val svc-text-off';
                        } else {
                            dot.className = 'svc-dot dot-dim';
                            lbl.textContent = 'STOP';
                            lbl.className = 'stat-val svc-text-dim';
                        }
                    });
                })();

                // DMR actual-connection badge — warns when ABInfo TLV port doesn't
                // match the inferred mode (e.g. TGIF UI but AB still on BM port).
                (function() {
                    const badge = document.getElementById('dmrActualBadge');
                    if (!badge) return;
                    const modeNet = d.mode === 'TGIF' ? 'TGIF' : (d.mode === 'BrandMeister' ? 'BM' : null);
                    const mismatch = modeNet && d.ab_actual_network !== 'unknown'
                        && d.ab_actual_network !== modeNet;
                    badge.style.display = mismatch ? '' : 'none';
                    if (mismatch) badge.textContent = '⚠ AB on ' + d.ab_actual_network;
                })();

                // AB — raw service state
                (function() {
                    const running = d.svc_analog === 'RUNNING';
                    document.getElementById('svc_analog').textContent = running ? 'RUN' : 'STOP';
                    document.getElementById('svc_analog').className   = running ? 'stat-val svc-text-on' : 'stat-val svc-text-off';
                    document.getElementById('dot_analog').className   = 'svc-dot ' + (running ? 'dot-on' : 'dot-off');
                })();

                // YSF health — driven by ysf_conn_state + actual gateway linkage.
                // LINK = gateway actively linked to a reflector (UDP socket on :42000).
                // RDY  = services up and relay connected, but gateway unlinked (inactivity disconnect).
                // WAIT = services up but audio relay not yet connected.
                // OFF  = services down.
                (function() {
                    const dot = document.getElementById('dot_ysf');
                    const lbl = document.getElementById('svc_ysf');
                    const gwBadge = document.getElementById('ysfGwStateBadge');
                    const st  = d.ysf_conn_state;
                    if (st === 'idle') {
                        if (d.ysf_gw_linked) {
                            dot.className = 'svc-dot dot-on'; lbl.textContent = 'LINK';
                            lbl.className = 'stat-val svc-text-on';
                        } else {
                            dot.className = 'svc-dot dot-warn'; lbl.textContent = 'RDY';
                            lbl.className = 'stat-val svc-text-warn';
                        }
                    } else if (st === 'starting') {
                        dot.className = 'svc-dot dot-warn'; lbl.textContent = 'WAIT';
                        lbl.className = 'stat-val svc-text-warn';
                    } else {
                        dot.className = 'svc-dot dot-off'; lbl.textContent = 'OFF';
                        lbl.className = 'stat-val svc-text-off';
                    }
                    // Panel badge: show GW STANDBY when services are up but not linked and nothing active
                    if (gwBadge) {
                        gwBadge.style.display = (st === 'idle' && !d.ysf_gw_linked && !_ysfActive) ? '' : 'none';
                    }
                })();

                // USRP: three states — live packets now / confirmed at least once / never seen
                (function() {
                    const usrpEl  = document.getElementById('svc_usrp');
                    const usrpDot = document.getElementById('dot_usrp');
                    if (d.usrp_connected) {
                        usrpEl.textContent = 'CONN';
                        usrpEl.className   = 'stat-val svc-text-on';
                        usrpDot.className  = 'svc-dot dot-on';
                    } else if (d.usrp_ever_connected) {
                        usrpEl.textContent = 'IDLE';
                        usrpEl.className   = 'stat-val svc-text-warn';
                        usrpDot.className  = 'svc-dot dot-warn';
                    } else {
                        usrpEl.textContent = 'OFF';
                        usrpEl.className   = 'stat-val svc-text-off';
                        usrpDot.className  = 'svc-dot dot-off';
                    }
                })();
            } catch(e) {
                log('Poll failed: ' + e, 'error');
            }
        }

        // -------------------------
        // ALLSTAR
        // -------------------------
        var asPlayer    = null;
        var allstarOpen = false;

        function toggleAllstar() { openAsModal(); }

        // Allstar Controls modal
        function openAsModal() {
            document.getElementById('asModal').style.display = 'flex';
            pollAllstarStatus();
        }
        function closeAsModal() { document.getElementById('asModal').style.display = 'none'; }
        function closeAsModalIfBackdrop(e) {
            if (e.target === document.getElementById('asModal')) closeAsModal();
        }

        // Allstar Quick Tune / Favorites modal
        function openAsQuickTuneModal() {
            document.getElementById('asQuickTuneModal').style.display = 'flex';
            loadAsFavorites();
        }
        function closeAsQuickTuneModal() { document.getElementById('asQuickTuneModal').style.display = 'none'; }
        function closeAsQuickTuneModalIfBackdrop(e) {
            if (e.target === document.getElementById('asQuickTuneModal')) closeAsQuickTuneModal();
        }

        async function loadAsFavorites() {
            try {
                const r = await fetch('/api/as_favorites');
                const favs = await r.json();
                _asFavsCache = favs || [];
                renderAsFavs(favs);
                if (_asDirectLink) _setDirectLink(_asDirectLink);
            } catch(e) { console.error('loadAsFavorites:', e); }
        }

        function renderAsFavs(favs) {
            const container = document.getElementById('asFavList');
            if (!favs || favs.length === 0) {
                container.innerHTML = '<div class="qt-empty">None saved</div>';
                return;
            }
            container.innerHTML = favs.map(f => `
                <div class="qt-fav-row">
                    <span class="qt-fav-label">${f.label ? escHtml(f.label) : ''} <span style="color:#888;font-size:11px;">${escHtml(f.node)}</span></span>
                    <button class="btn-tune" onclick="quickConnectNode('${escHtml(f.node)}')">&#9654; Connect</button>
                    <button class="btn-danger-sm" onclick="removeAsFav('${escHtml(f.node)}')" title="Remove">&#10005;</button>
                </div>`).join('');
        }

        async function saveAsFavorite() {
            const node  = document.getElementById('asNodeFavInput').value.trim();
            const label = document.getElementById('asNodeFavLabel').value.trim();
            if (!node) return;
            const r = await fetch('/api/as_favorites', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({node, label})
            });
            const d = await r.json();
            log(d.message, d.ok ? 'ok' : 'error');
            if (d.ok) {
                document.getElementById('asNodeFavInput').value = '';
                document.getElementById('asNodeFavLabel').value = '';
                loadAsFavorites();
            }
        }

        async function removeAsFav(node) {
            const r = await fetch('/api/as_favorites/' + encodeURIComponent(node), {method: 'DELETE'});
            const d = await r.json();
            if (d.ok) loadAsFavorites();
        }

        async function quickConnectNode(node) {
            closeAsQuickTuneModal();

            // Unlink the first connected node only — downstream nodes drop automatically
            const firstLinked = _asDirectLink && _asDirectLink[0];
            if (firstLinked) {
                log('Quick connect: unlinking ' + firstLinked + '…', 'ok');
                try {
                    const r = await fetch('/api/allstar/unlink', {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({node: firstLinked})
                    });
                    const d = await r.json();
                    log(d.message, d.ok ? 'ok' : 'error');
                } catch(e) { log('Unlink error: ' + e, 'error'); }
                // Short delay to let the node settle before relinking
                await new Promise(res => setTimeout(res, 3000));
            }

            document.getElementById('asRemoteNode').value = node;
            allstarLink('monitor');
        }

        function escHtml(s) {
            return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
        }

        function allstarConnect() {
            fetch('/api/allstar/connect', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: '{}'
            })
            .then(r => r.json())
            .then(d => {
                log(d.message, d.ok ? 'ok' : 'error');
                setTimeout(pollAllstarStatus, 1500);
                setTimeout(pollAllstarStatus, 4000);
            })
            .catch(e => log('Allstar connect: ' + e, 'error'));
        }

        var _asDirectLink = null;
        var _asFavsCache  = [];       // cached favorites for label lookups
        var _prevLinkedNodes = null;  // tracks last known set for change detection
        var _nodeToastDuration = parseInt(localStorage.getItem('nodeToastDuration') || '10', 10);
        var _nodeAlertSound    = localStorage.getItem('nodeAlertSound') !== '0';  // default on
        var _alertAudioCtx     = null;

        function _getAlertCtx() {
            if (!_alertAudioCtx) _alertAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
            return _alertAudioCtx;
        }

        function _playNodeAlert(type) {
            if (!_nodeAlertSound) return;
            try {
                const ctx   = _getAlertCtx();
                const freqs = type === 'connect' ? [523, 659, 784] : [784, 659, 523];  // C5→E5→G5 or reverse
                freqs.forEach((freq, i) => {
                    const osc  = ctx.createOscillator();
                    const gain = ctx.createGain();
                    osc.type = 'sine';
                    osc.frequency.value = freq;
                    osc.connect(gain);
                    gain.connect(ctx.destination);
                    const t = ctx.currentTime + i * 0.18;
                    gain.gain.setValueAtTime(0, t);
                    gain.gain.linearRampToValueAtTime(0.45, t + 0.01);
                    gain.gain.setValueAtTime(0.45, t + 0.12);
                    gain.gain.exponentialRampToValueAtTime(0.001, t + 0.17);
                    osc.start(t);
                    osc.stop(t + 0.18);
                });
            } catch(e) {}
        }

        function setNodeToastDuration(val) {
            const n = Math.max(2, Math.min(60, parseInt(val, 10) || 10));
            _nodeToastDuration = n;
            localStorage.setItem('nodeToastDuration', n);
            const el = document.getElementById('nodeToastDurationInput');
            if (el) el.value = n;
        }

        function setNodeAlertSound(enabled) {
            _nodeAlertSound = !!enabled;
            localStorage.setItem('nodeAlertSound', enabled ? '1' : '0');
        }

        (function() {
            const dur = document.getElementById('nodeToastDurationInput');
            if (dur) dur.value = _nodeToastDuration;
            const chk = document.getElementById('nodeAlertSoundChk');
            if (chk) chk.checked = _nodeAlertSound;
        })();

        var _nodeToastTimer = null;

        function _showNodeToast(lines) {
            // lines: array of {text, type} — up to 4, shown in one popup.
            // type 'connect' or 'disconnect' per line; popup border color from first entry.
            const c = document.getElementById('nodeToastContainer');
            if (!c) return;
            // Remove any existing toast immediately.
            while (c.firstChild) c.removeChild(c.firstChild);
            if (_nodeToastTimer) { clearTimeout(_nodeToastTimer); _nodeToastTimer = null; }
            if (!lines.length) return;
            const dominantType = lines[0].type;
            const t = document.createElement('div');
            t.className = 'node-toast' + (dominantType === 'disconnect' ? ' disconnect' : '');
            t.innerHTML = lines.map(l => {
                const color = l.type === 'connect' ? '#88ff88' : '#ff8888';
                return `<div style="color:${color}">${l.text}</div>`;
            }).join('');
            c.appendChild(t);
            _nodeToastTimer = setTimeout(() => {
                t.classList.add('fade-out');
                setTimeout(() => { if (c.contains(t)) c.removeChild(t); }, 500);
                _nodeToastTimer = null;
            }, _nodeToastDuration * 1000);
        }

        function _checkNodeChanges(nodes) {
            const newSet = new Set((nodes || []).map(n => n.node));
            const oldSet = new Set((_prevLinkedNodes || []).map(n => n.node));
            if (_prevLinkedNodes !== null) {
                const lines = [];
                newSet.forEach(n => { if (!oldSet.has(n) && lines.length < 4) lines.push({text: 'Node ' + n + ' connected',    type: 'connect'}); });
                oldSet.forEach(n => { if (!newSet.has(n) && lines.length < 4) lines.push({text: 'Node ' + n + ' disconnected', type: 'disconnect'}); });
                if (lines.length) {
                    _showNodeToast(lines);
                    _playNodeAlert(lines[0].type);
                }
            }
            _prevLinkedNodes = nodes ? [...nodes] : [];
        }

        var _dmrToastTimer = null;
        var _activeDmrTg     = null;
        var _activeDmrTgName = null;

        function _showDmrToast(tg, tgName, callsign, type) {
            const c = document.getElementById('nodeToastContainer');
            if (!c) return;
            // Remove any existing DMR toast
            const old = document.getElementById('dmrToast');
            if (old) old.remove();
            if (_dmrToastTimer) { clearTimeout(_dmrToastTimer); _dmrToastTimer = null; }
            const t = document.createElement('div');
            t.id = 'dmrToast';
            t.className = 'node-toast dmr';
            const label    = type === 'disconnect' ? 'TG Disconnected' : 'TG Connected';
            const color    = type === 'disconnect' ? '#ff8888' : '#ffe066';
            const tgLine   = `<div style="color:${color}">${label}</div>`;
            const numLine  = `<div>TG ${tg}</div>`;
            const nameLine = tgName ? `<div style="font-size:0.75em;color:#ffd040;">${tgName}</div>` : '';
            t.innerHTML = tgLine + numLine + nameLine;
            c.appendChild(t);
            _dmrToastTimer = setTimeout(() => {
                t.classList.add('fade-out');
                setTimeout(() => { if (t.parentNode) t.parentNode.removeChild(t); }, 500);
                _dmrToastTimer = null;
            }, _nodeToastDuration * 1000);
        }

        function _setDirectLink(nodes) {
            // accepts a single node string, array of node strings, or null/empty
            const list = Array.isArray(nodes) ? nodes.filter(Boolean) : (nodes ? [nodes] : []);
            _asDirectLink = list.length ? list : null;
            const badge = document.getElementById('asDirectLinkBadge');
            const nodeEl = document.getElementById('asDirectLinkNode');
            if (_asDirectLink) {
                const first = _asDirectLink[0];
                const fav = _asFavsCache.find(f => f.node === String(first));
                nodeEl.textContent = fav && fav.label ? fav.label + ' (' + first + ')' : first;
                badge.style.display = '';
            } else {
                badge.style.display = 'none';
                nodeEl.textContent = '';
            }
        }

        function allstarDisconnect() {
            fetch('/api/allstar/disconnect', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
            })
            .then(r => r.json())
            .then(d => {
                log(d.message, 'warn');
                _setDirectLink(null);
                if (asPlayer && asPlayer.isPlaying()) {
                    asPlayer.stop();
                    _syncAsAudioBtns(false);
                }
                pollAllstarStatus();
            });
        }

        function allstarLink(mode) {
            const remote = document.getElementById('asRemoteNode').value.trim();
            if (!remote) { log('Enter a remote node number', 'error'); return; }
            fetch('/api/allstar/link', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({node: remote, mode})
            })
            .then(r => r.json())
            .then(d => {
                log(d.message, d.ok ? 'ok' : 'error');
                if (d.ok) _setDirectLink(remote);
            })
            .catch(e => log('Allstar link: ' + e, 'error'));
        }

        function allstarUnlink() {
            const remote = document.getElementById('asRemoteNode').value.trim();
            if (!remote) { log('Enter a remote node number', 'error'); return; }
            fetch('/api/allstar/unlink', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({node: remote})
            })
            .then(r => r.json())
            .then(d => {
                log(d.message, d.ok ? 'ok' : 'error');
                if (d.ok) _setDirectLink(null);
            })
            .catch(e => log('Allstar unlink: ' + e, 'error'));
        }

        function allstarSendCmd(cmd) {
            fetch('/api/allstar/command', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({cmd})
            })
            .then(r => r.json())
            .then(d => log(d.message, d.ok ? 'ok' : 'error'))
            .catch(e => log('Allstar command: ' + e, 'error'));
        }

        function allstarCommand() {
            const cmd = document.getElementById('asCommand').value.trim();
            if (!cmd) { log('Enter a command', 'error'); return; }
            fetch('/api/allstar/command', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({cmd})
            })
            .then(r => r.json())
            .then(d => log(d.message, d.ok ? 'ok' : 'error'))
            .catch(e => log('Allstar command: ' + e, 'error'));
        }

        function _syncAsAudioBtns(active) {
            ['btnAsAudio', 'btnAsAudioSidebar', 'mobBtnAsMonitor'].forEach(id => {
                const el = document.getElementById(id);
                if (el) el.classList.toggle('active', active);
            });
            const row = document.getElementById('asSidebarSection');
            if (row) row.classList.toggle('audio-on', active);
        }

        async function toggleAllstarAudio(btn) {
            if (!asPlayer) asPlayer = new AllstarPlayer();
            if (asPlayer.isPlaying()) {
                asPlayer.stop();
                _syncAsAudioBtns(false);
                log('Allstar audio stopped', 'warn');
            } else {
                await asPlayer.play();
                _syncAsAudioBtns(true);
                log('Allstar audio started', 'ok');
            }
        }

        function setAllstarVolume(val) {
            val = parseInt(val);
            document.getElementById('asVolDisplay').textContent = val + '%';
            document.getElementById('asVolSlider').value = val;
            document.getElementById('asVolSlider').style.setProperty('--vol-pct', val + '%');
            if (!_asMuted && asPlayer) {
                const effective = _trDucking ? val * TR_DUCK_LEVEL : val;
                asPlayer.setVolume(effective);
            }
            localStorage.setItem('asVolume', val);
        }

        var _asPoller = null;

        async function pollAllstarStatus() {
            try {
                const res = await fetch('/api/allstar/status');
                const d   = await res.json();
                const badge  = document.getElementById('asStateBadge');
                const nodeEl = document.getElementById('asNodeBadge');
                const sMap = {
                    idle:       ['',              'conn-offline',  false],
                    connecting: ['CONNECTING...', 'conn-starting', true],
                    connected:  ['',              'conn-idle',     false],
                    error:      ['NOT CONNECTED', 'conn-offline',  true],
                };
                const [label, cls, show] = sMap[d.state] || ['NOT CONNECTED', 'conn-offline', true];
                if (show || d.error) {
                    badge.textContent  = d.error || label;
                    badge.className    = 'conn-badge ' + cls;
                    badge.style.display = '';
                } else {
                    badge.style.display = 'none';
                }
                nodeEl.textContent = d.node || '--';
                // Prefer linked_nodes (live IAX2 'L' frames) over direct_links (dispatcher-managed).
                // linked_nodes reflects external changes; direct_links is only updated by this app.
                _checkNodeChanges(d.state === 'connected' ? (d.linked_nodes || []) : []);
                // Pill: show OUT direct links (from rpt lstats) — works regardless of connect method.
                // Fall back to dispatcher direct_links if lstats hasn't populated yet.
                const _outLinks = (d.lstats_links || []).filter(l => l.direction === 'OUT').map(l => l.node);
                const _pillNodes = _outLinks.length ? _outLinks
                    : (d.direct_links && d.direct_links.length ? d.direct_links : null);
                _setDirectLink(d.state === 'connected' && _pillNodes ? _pillNodes : null);
                // Update both the modal node list and the panel row sub-line.
                // Sort: direct OUT links (we connected to them) first, then IN, then rest numeric.
                // lstats_links from rpt lstats catches all direct links regardless of how connected.
                const _outSet = new Set((d.lstats_links || []).filter(l => l.direction === 'OUT').map(l => l.node));
                const _inSet  = new Set((d.lstats_links || []).filter(l => l.direction === 'IN').map(l => l.node));
                const _sortedNodes = [...(d.linked_nodes || [])].sort((a, b) => {
                    const aPri = _outSet.has(a.node) ? 0 : _inSet.has(a.node) ? 1 : 2;
                    const bPri = _outSet.has(b.node) ? 0 : _inSet.has(b.node) ? 1 : 2;
                    if (aPri !== bPri) return aPri - bPri;
                    return parseInt(a.node) - parseInt(b.node);
                });
                const modeLabel = {R: 'Mon', T: 'Xcv', M: 'Mon', L: 'Loc'};
                const BAR_MAX = 4;
                function _renderNodeHtml(nodes, maxShow) {
                    const show = maxShow ? nodes.slice(0, maxShow) : nodes;
                    const overflow = maxShow && nodes.length > maxShow ? nodes.length - maxShow : 0;
                    const html = show.map(n => {
                        const fav = _asFavsCache.find(f => f.node === String(n.node));
                        const label = fav && fav.label ? fav.label : n.node;
                        return `<span style="display:inline-block;margin-right:10px;">` +
                               `<span style="color:#7e7;">${label}</span>` +
                               `<span style="color:#aaa;font-size:10px;"> ${modeLabel[n.mode] || n.mode}</span>` +
                               `</span>`;
                    }).join('');
                    return overflow ? html + `<span style="color:#666;font-size:10px;">+${overflow}</span>` : html;
                }
                const nodeListEl  = document.getElementById('asNodeList');
                const nodeListBar = document.getElementById('asNodeListBar');
                const hasNodes = d.state === 'connected' && _sortedNodes.length > 0;
                const nodesHtmlFull = hasNodes ? _renderNodeHtml(_sortedNodes, BAR_MAX) : null;
                const nodesHtmlBar  = hasNodes ? _renderNodeHtml(_sortedNodes, BAR_MAX) : null;
                const noneText  = d.state === 'connected' ? '(none)' : '--';
                if (nodeListEl)  { if (nodesHtmlFull) nodeListEl.innerHTML  = nodesHtmlFull; else nodeListEl.textContent  = noneText; }
                if (nodeListBar) { if (nodesHtmlBar)  nodeListBar.innerHTML = nodesHtmlBar;  else nodeListBar.textContent = noneText; }
                const asSec = document.getElementById('asSidebarSection');
                const wasActive = asSec && asSec.classList.contains('as-rx');
                const nowActive = !!(d.state === 'connected' && d.active);
                if (nowActive && !wasActive) log('Allstar RX: signal on node ' + (d.node || '--'), 'ok');
                if (!nowActive && wasActive) log('Allstar RX: signal cleared', 'info');
                if (asSec) {
                    asSec.classList.toggle('as-connected', d.state === 'connected');
                    asSec.classList.toggle('as-rx',      nowActive);
                    asSec.classList.toggle('rx-active',  nowActive);
                    if (nowActive && !wasActive && typeof setVolBarSrc === 'function') setVolBarSrc('as');
                }
                ['btnAsAudio', 'btnAsAudioSidebar', 'mobBtnAsMonitor'].forEach(id => {
                    const el = document.getElementById(id);
                    if (el) el.classList.toggle('streaming', !!(d.state === 'connected' && d.active) && el.classList.contains('active'));
                });

                const btnConn = document.getElementById('btnAsConnect');
                const btnDisc = document.getElementById('btnAsDisconnect');
                const connected = (d.state === 'connected');
                if (btnConn) btnConn.disabled = (d.state === 'connected' || d.state === 'connecting');
                if (btnDisc) btnDisc.disabled = (d.state === 'idle' || d.state === 'error');
                ['btnPTT', 'mobBtnPTT', 'btnPTTOv'].forEach(id => {
                    const b = document.getElementById(id);
                    if (b) b.disabled = !connected;
                });
                if (!connected) _pttTeardown();
                else            _pttInitAudio();  // pre-warm mic+ctx+worklet; no-op if ready

                // keep polling while connected; stop when offline
                if (d.state === 'connected' || d.state === 'connecting') {
                    if (!_asPoller) _asPoller = setInterval(pollAllstarStatus, 400);
                } else {
                    if (_asPoller) { clearInterval(_asPoller); _asPoller = null; }
                    _prevLinkedNodes = null;
                    ['asNodeList', 'asNodeListBar'].forEach(id => {
                        const el = document.getElementById(id);
                        if (el) el.textContent = '--';
                    });
                }
            } catch(e) { /* sidebar badge stays stale — non-fatal */ }
        }

        class AllstarPlayer {
            constructor() {
                this.ws      = null;
                this._wp     = null;
                this.playing = false;
                this._vol    = 1.0;
            }

            async play() {
                this._wp = new WorkletPlayer(8000);
                try {
                    await this._wp.init();
                } catch(e) {
                    log('Allstar AudioWorklet failed: ' + e, 'error');
                    this._wp = null;
                    return;
                }
                this._wp.volume(this._vol);

                const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                const url   = proto + '//' + location.host + '/ws/allstar-audio';
                this.ws = new WebSocket(url);
                this.ws.binaryType = 'arraybuffer';
                this.ws.onmessage  = (e) => {
                    if (this._wp) this._wp.feed(new Uint8Array(e.data));
                };
                this.ws.onclose = () => {
                    if (this.playing) setTimeout(() => this.play(), 3000);
                };
                this.playing = true;
            }

            stop() {
                this.playing = false;
                if (this.ws)  { this.ws.close(); this.ws = null; }
                if (this._wp) { this._wp.stop(); this._wp = null; }
            }

            isPlaying() { return this.playing; }

            setVolume(v) {
                this._vol = v / 100;
                if (this._wp) this._wp.volume(this._vol);
            }
        }

        setInterval(pollAllstarStatus, 10000);

        // -------------------------
        // PTT HOLD-TO-TALK
        // -------------------------
        // Persistent across presses (torn down on Allstar disconnect)
        let _pttCtx = null, _pttStream = null, _pttNode = null, _pttAnalyser = null;
        let _pttWs = null, _pttWsKeepalive = null;
        let _pttActive = false;
        let _micDeviceId = null;
        let _micTestRaf = null;

        async function populateMicDevices() {
            try {
                const devices = await navigator.mediaDevices.enumerateDevices();
                const sel = document.getElementById('micDeviceSelect');
                const prev = sel.value;
                while (sel.options.length > 1) sel.remove(1);
                let found = false;
                devices.filter(d => d.kind === 'audioinput').forEach(d => {
                    const opt = document.createElement('option');
                    opt.value = d.deviceId;
                    opt.textContent = d.label || ('Mic ' + d.deviceId.slice(0, 8));
                    sel.appendChild(opt);
                    if (d.deviceId === prev) { opt.selected = true; found = true; }
                });
                if (!found && sel.options.length > 1) {
                    sel.selectedIndex = 1;
                    _micDeviceId = sel.value;
                }
            } catch(e) { console.warn('enumerateDevices failed:', e); }
        }

        function onMicDeviceChange() {
            _micDeviceId = document.getElementById('micDeviceSelect').value || null;
            // Tear down and re-init the audio stream so the new device takes effect.
            // Skip if PTT is active (can't swap mid-transmission).
            if (_pttActive) return;
            if (_pttNode)   { try { _pttNode.disconnect(); } catch(e) {} _pttNode = null; }
            if (_pttCtx)    { _pttCtx.close().catch(() => {}); _pttCtx = null; }
            if (_pttStream) { _pttStream.getTracks().forEach(t => t.stop()); _pttStream = null; }
            _pttAnalyser = null;
            _pttInitAudio().catch(() => {});
        }

        // Retry getUserMedia up to 3 times for Bluetooth HFP devices that need time
        // to switch profiles or release an exclusive Windows audio lock.
        const _BT_RETRYABLE = new Set(['OverconstrainedError', 'NotFoundError', 'NotReadableError']);
        async function _getMicWithRetry(audioConstraints, label) {
            const maxTries = 4, delayMs = 1500;
            for (let attempt = 1; attempt <= maxTries; attempt++) {
                try {
                    return await navigator.mediaDevices.getUserMedia({ audio: audioConstraints });
                } catch(e) {
                    const retryable = _BT_RETRYABLE.has(e.name) && audioConstraints.deviceId;
                    if (retryable && attempt < maxTries) {
                        log(label + ': device not ready (' + e.name + ') — attempt ' + attempt + '/' + maxTries + ', retrying in ' + (delayMs/1000) + 's...', 'warn');
                        await new Promise(r => setTimeout(r, delayMs));
                    } else {
                        if (retryable) log(label + ': could not open device after ' + maxTries + ' attempts. Check that no other app (Teams, Discord, Windows voice features) has the mic open exclusively.', 'error');
                        throw e;
                    }
                }
            }
        }

        // One-shot mic test: open mic for 3 seconds, show level, then release device
        async function testMic() {
            if (_pttActive) { log('Release PTT before testing mic', 'warn'); return; }
            const btn = document.getElementById('btnMicTest');
            if (btn) btn.disabled = true;
            let stream, ctx;
            try {
                const baseAudio = { echoCancellation: false, noiseSuppression: false };
                const audioConstraints = _micDeviceId
                    ? { ...baseAudio, deviceId: { exact: _micDeviceId } }
                    : baseAudio;
                stream = await _getMicWithRetry(audioConstraints, 'Mic test');
                await populateMicDevices();  // grant → labels now available
                const track = stream.getAudioTracks()[0];
                log('Mic test: ' + (track ? track.label : 'no track') + ' | ready=' + (track && track.readyState) + ' muted=' + (track && track.muted), 'ok');
                ctx = new AudioContext();
                await ctx.resume();
                log('Mic test: AudioContext rate=' + ctx.sampleRate + ' state=' + ctx.state, 'ok');
                const analyser = ctx.createAnalyser();
                analyser.fftSize = 256;
                ctx.createMediaStreamSource(stream).connect(analyser);
                const buf = new Uint8Array(analyser.frequencyBinCount);
                const bar = document.getElementById('micMeterBar');
                const end = Date.now() + 5000;
                await new Promise(resolve => {
                    (function tick() {
                        _micTestRaf = requestAnimationFrame(() => {
                            analyser.getByteTimeDomainData(buf);
                            let peak = 0;
                            for (let i = 0; i < buf.length; i++) peak = Math.max(peak, Math.abs(buf[i]-128)/128);
                            const pct = Math.min(100, peak * 200);
                            if (bar) { bar.style.width = pct + '%'; bar.style.background = pct > 80 ? '#ff4400' : pct > 50 ? '#ffaa00' : '#00cc44'; }
                            if (Date.now() < end) tick(); else resolve();
                        });
                    })();
                });
            } catch(e) {
                log('Mic test failed: ' + e.message, 'error');
            } finally {
                if (_micTestRaf) { cancelAnimationFrame(_micTestRaf); _micTestRaf = null; }
                if (stream) stream.getTracks().forEach(t => t.stop());
                if (ctx) { try { ctx.close(); } catch(e) {} }
                const bar = document.getElementById('micMeterBar');
                if (bar) bar.style.width = '0%';
                if (btn) btn.disabled = false;
            }
        }

        function _setPTTKeyed(keyed) {
            ['btnPTT', 'mobBtnPTT', 'btnPTTOv'].forEach(id => {
                const b = document.getElementById(id);
                if (b) b.classList.toggle('keyed', keyed);
            });
        }


        // One-time audio setup: mic + AudioContext + AudioWorklet.
        // Kept alive between presses so each PTT press is instant (just a WS open).
        async function _pttInitAudio() {
            if (_pttCtx && _pttNode && _pttStream) return;  // already ready
            try {
                // Radio TX: disable all browser DSP — echo cancellation zeroes the
                // mic when RX audio is playing, and noise suppression/AGC mangle
                // voice levels that the radio network expects to be unprocessed.
                const pttAudio = _micDeviceId
                    ? { deviceId: { exact: _micDeviceId }, echoCancellation: false, noiseSuppression: false, autoGainControl: false }
                    : { echoCancellation: false, noiseSuppression: false, autoGainControl: false };
                _pttStream = await _getMicWithRetry(pttAudio, 'PTT');
                populateMicDevices().catch(() => {});  // labels now available (Firefox needs this)
                const _track = _pttStream.getAudioTracks()[0];
                const _settings = _track ? _track.getSettings() : {};
                log('PTT mic: ' + (_track ? _track.label : 'none') + ' ec=' + _settings.echoCancellation + ' muted=' + (_track && _track.muted), 'ok');
                if (_pttCtx) { try { await _pttCtx.close(); } catch(e) {} }
                _pttCtx = new AudioContext();
                await _pttCtx.resume();
                await _pttCtx.audioWorklet.addModule('/api/ptt-worklet.js');
                const ratio = Math.max(1, Math.round(_pttCtx.sampleRate / 8000));
                _pttNode = new AudioWorkletNode(_pttCtx, 'mic-decimator', { processorOptions: { ratio } });
                _pttAnalyser = _pttCtx.createAnalyser();
                _pttAnalyser.fftSize = 256;
                const src = _pttCtx.createMediaStreamSource(_pttStream);
                // Firefox: MediaStreamAudioSourceNode must have its own path to
                // destination or its pull-graph scheduler won't render it, leaving
                // AudioWorkletNode inputs as silence.  Zero-gain node suppresses output.
                const _srcKeepAlive = _pttCtx.createGain();
                _srcKeepAlive.gain.value = 0;
                src.connect(_srcKeepAlive);
                _srcKeepAlive.connect(_pttCtx.destination);
                src.connect(_pttAnalyser);
                src.connect(_pttNode);
                _pttNode.connect(_pttCtx.destination);
                log('PTT: audio ready (rate=' + _pttCtx.sampleRate + ' ratio=' + ratio + ')', 'ok');
            } catch(e) {
                log('PTT: audio init failed [' + e.name + ']: ' + e.message, 'error');
                if (_pttNode)   { try { _pttNode.disconnect(); } catch(_) {} _pttNode = null; }
                if (_pttCtx)    { try { await _pttCtx.close(); } catch(_) {} _pttCtx = null; }
                if (_pttStream) { _pttStream.getTracks().forEach(t => t.stop()); _pttStream = null; }
                _pttAnalyser = null;
            }
            // Pre-open TX WebSocket after audio is ready.  Failure here is non-fatal
            // — the WebSocket will reconnect when PTT is first pressed.
            if (_pttCtx && _pttNode && _pttStream) {
                try {
                    await _openPttTxWs();
                } catch(_) {}
                if (!_pttWsKeepalive) {
                    _pttWsKeepalive = setInterval(() => {
                        if (!_pttActive && (!_pttWs || _pttWs.readyState !== WebSocket.OPEN))
                            _openPttTxWs().catch(() => {});
                    }, 25000);
                }
            }
        }

        // Open (or reuse) the persistent TX WebSocket.
        async function _openPttTxWs() {
            if (_pttWs && _pttWs.readyState === WebSocket.OPEN) return;
            if (_pttWs) { try { _pttWs.close(); } catch(_) {} }
            const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
            const ws = new WebSocket(proto + '//' + location.host + '/ws/allstar-tx');
            ws.binaryType = 'arraybuffer';
            await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
            _pttWs = ws;
            ws.onclose = () => { if (_pttWs === ws) _pttWs = null; };
            log('PTT TX WebSocket connected', 'ok');
        }

        // Full teardown — called when Allstar disconnects.
        async function _pttTeardown() {
            pttStop();
            if (_pttWsKeepalive) { clearInterval(_pttWsKeepalive); _pttWsKeepalive = null; }
            if (_pttWs)     { try { _pttWs.close(); } catch(e) {} _pttWs = null; }
            if (_pttNode)   { try { _pttNode.disconnect(); } catch(e) {} _pttNode = null; }
            if (_pttCtx)    { try { await _pttCtx.close(); } catch(e) {} _pttCtx = null; }
            if (_pttStream) { _pttStream.getTracks().forEach(t => t.stop()); _pttStream = null; }
            _pttAnalyser = null;
        }

        async function pttStart() {
            if (_pttActive) return;
            const btnMain = document.getElementById('btnPTT');
            if (btnMain && btnMain.disabled) return;
            _pttActive = true;
            _setPTTKeyed(true);
            log('Allstar TX: keyed up', 'ok');

            try {
                // Initialize once; no-op on subsequent presses.
                if (!_pttCtx || !_pttNode || !_pttStream) {
                    await _pttInitAudio();
                    if (!_pttCtx || !_pttNode || !_pttStream)
                        throw new Error('PTT audio not ready');
                }
                // Resume in case the browser suspended the AudioContext.
                if (_pttCtx && _pttCtx.state !== 'running') await _pttCtx.resume();
                if (!_pttActive) { pttStop(); return; }  // released during init

                // Ensure the persistent TX WebSocket is open (reconnect if dropped).
                if (!_pttWs || _pttWs.readyState !== WebSocket.OPEN)
                    await _openPttTxWs();
                if (!_pttActive) { pttStop(); return; }
                _pttWs.send('start');

                let _txPeak = 0, _txChunks = 0;
                _pttNode.port.onmessage = (e) => {
                    _txChunks++;
                    const v = new Int16Array(e.data);
                    for (let i = 0; i < v.length; i++) { const a = Math.abs(v[i]); if (a > _txPeak) _txPeak = a; }
                    if (_txChunks === 10) console.log('TX audio check (10 chunks): peak=' + _txPeak + ' byteLen=' + e.data.byteLength);
                    if (_pttWs && _pttWs.readyState === WebSocket.OPEN) _pttWs.send(e.data);
                };
                _pttNode.port.postMessage('start');  // signal worklet to begin sending frames

                // VU meter
                if (_pttAnalyser) {
                    const pttBuf = new Uint8Array(_pttAnalyser.frequencyBinCount);
                    const bar = document.getElementById('micMeterBar');
                    let rafId;
                    (function meterTick() {
                        rafId = requestAnimationFrame(meterTick);
                        _pttAnalyser.getByteTimeDomainData(pttBuf);
                        let peak = 0;
                        for (let i = 0; i < pttBuf.length; i++) {
                            const v = Math.abs(pttBuf[i] - 128) / 128;
                            if (v > peak) peak = v;
                        }
                        const pct = Math.min(100, peak * 200);
                        if (bar) { bar.style.width = pct + '%'; bar.style.background = pct > 80 ? '#ff4400' : pct > 50 ? '#ffaa00' : '#00cc44'; }
                    })();
                    _pttNode._stopMeter = () => cancelAnimationFrame(rafId);
                }

            } catch(err) {
                console.error('PTT start failed:', err);
                log('PTT error [' + err.name + ']: ' + err.message, 'error');
                pttStop();
            }
        }

        function pttStop() {
            if (!_pttActive) return;
            _pttActive = false;
            _setPTTKeyed(false);
            log('Allstar TX: unkeyed', 'info');
            if (_pttNode && _pttNode._stopMeter) { _pttNode._stopMeter(); _pttNode._stopMeter = null; }
            if (_pttNode) { _pttNode.port.postMessage('stop'); _pttNode.port.onmessage = null; }
            if (_pttWs && _pttWs.readyState === WebSocket.OPEN) { try { _pttWs.send('stop'); } catch(e) {} }
            const bar = document.getElementById('micMeterBar');
            if (bar) bar.style.width = '0%';
        }

        // Wire PTT buttons — start on the button, stop on document so release
        // is always caught even if the cursor/finger leaves the element.
        // Avoid pointercancel: it fires when the keyed CSS animation shifts layout.
        function _wirePTTButton(id) {
            const btn = document.getElementById(id);
            if (!btn) return;
            btn.addEventListener('mousedown', (e) => {
                if (e.button !== 0 || btn.disabled) return;
                e.preventDefault();
                pttStart();
            });
            btn.addEventListener('touchstart', (e) => {
                if (btn.disabled) return;
                e.preventDefault();  // prevent ghost mousedown after touch
                pttStart();
            }, { passive: false });
        }
        // Single document-level release handlers — always fires regardless of where
        // the pointer ends up, avoiding any element-level event-capture issues.
        document.addEventListener('mouseup',     () => pttStop());
        document.addEventListener('touchend',    () => pttStop());
        document.addEventListener('touchcancel', () => pttStop());

        // -------------------------
        // STARTUP
        // -------------------------

        // On mobile, collapse all panels for a clean minimal view
        if (window.innerWidth <= 600) {
            dispatchLogOpen = false;
            // allstarBody already starts collapsed by default
        }

        // -------------------------
        // SCANNER (TRUNK RECORDER)
        // -------------------------
        var _trCalls      = [];       // history mirror (newest first)
        var _trSystems    = {};       // short_name → label
        var _trQueue      = [];       // playback queue (oldest first)
        var _trPlaying    = null;     // call object currently playing
        var _trLastCall   = null;     // last call played (persists after audio ends)
        var _trPaused     = false;
        var _trAutoplay   = true;
        var _trAudioEnabled = true;
        var _trDisabled   = {};       // 'system:tg' → true (disabled), 'avoided' → true (avoided/reddish)
        var _trAvoidLevelMap = {};    // 'system:tg' → 1..4 (current avoid level index)
        var _trDucking    = false;    // true while trunk audio is playing and other protos are ducked
        var TR_DUCK_LEVEL = 0.15;     // duck others to 15% of their set volume
        var _trLockedSystem = null;   // when set, only calls from this system are played
        var _trLockedTg     = null;   // when set, only calls matching this talkgroup are played
        var _trConsoleTgs = {};       // system → [{id,tag,label,group,description}] for console grid
        var TR_INTER_CALL_MS   = 800;   // gap between calls in ms
        var TR_BATCH_WINDOW_MS = 3000;  // hold before playing first call after silence (out-of-order arrival window)
        var _trBatchTimer      = null;  // pending batch-window timeout id
        var _trHighWaterMark   = 0;    // highest start_time seen; late arrivals are flagged

        // Web Audio normalization chain state
        var _trNormEnabled    = false;
        var _trFilterEnabled  = false;
        var _trAudioCtx       = null;
        var _trAudioSrc       = null;   // MediaElementAudioSourceNode (created once)
        var _trNormPreGain    = null;   // +12 dB boost before compressor
        var _trNormCompressor = null;   // DynamicsCompressorNode
        var _trNormBypass     = null;   // direct bypass path when norm is off
        var _trMasterGain     = null;   // master volume — last node before destination
        var _trHPFilter       = null;   // highpass 300 Hz — removes low rumble
        var _trLPFilter       = null;   // lowpass 3400 Hz — removes hiss above voice band
        var _trPresenceEQ     = null;   // peaking +4 dB @ 2 kHz — voice presence boost

        // Persist & restore prefs
        (function _initTrPrefs() {
            const ap = localStorage.getItem('trAutoplay');
            _trAutoplay = ap === null ? true : ap === 'true';
            document.getElementById('trAutoplayChk').checked = _trAutoplay;
            try { _trDisabled = JSON.parse(localStorage.getItem('trDisabled') || '{}'); } catch(e) {}
            const ae = localStorage.getItem('trAudioEnabled');
            _trAudioEnabled = ae === null ? true : ae === 'true';
            _updateTrAudioBtn();
            const sv = parseInt(localStorage.getItem('trVolume') ?? '100');
            setTrVolume(sv);
            _trNormEnabled = localStorage.getItem('trNormEnabled') !== 'false';
            _updateTrNormBtn();
            _trFilterEnabled = localStorage.getItem('trFilterEnabled') === 'true';
            _updateTrFilterBtn();
        })();

        function saveTrPrefs() {
            _trAutoplay = document.getElementById('trAutoplayChk').checked;
            localStorage.setItem('trAutoplay', _trAutoplay);
        }

        function _saveTrDisabled() {
            localStorage.setItem('trDisabled', JSON.stringify(_trDisabled));
        }

        function _trKey(call) { return call.system + ':' + call.talkgroup; }

        function _isTrDisabled(call) {
            const v = _trDisabled[_trKey(call)];
            if (!v) return false;
            if (v === true) return true;                     // console-disabled
            if (v === 'avoided') return true;                // indefinite avoid
            if (typeof v === 'number') return v > Date.now(); // timed avoid: still active?
            return false;
        }

        // ---- Volume ----
        function setTrVolume(val) {
            val = parseInt(val);
            document.getElementById('trVolDisplay').textContent = val + '%';
            document.getElementById('trVolSlider').value = val;
            document.getElementById('trVolDisplayOv').textContent = val + '%';
            document.getElementById('trVolSliderOv').value = val;
            // When the Web Audio chain is active, audio.volume is bypassed by the
            // MediaElementSource node — drive the master gain node instead.
            if (_trMasterGain) {
                _trMasterGain.gain.value = val / 100;
            } else {
                document.getElementById('trAudio').volume = val / 100;
            }
            localStorage.setItem('trVolume', val);
        }

        function setTrVolumeOv(val) { setTrVolume(val); }

        // ---- Web Audio normalization chain ----
        function _trInitAudioChain() {
            if (_trAudioCtx) return;
            const audio = document.getElementById('trAudio');
            try {
                _trAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
                _trAudioSrc = _trAudioCtx.createMediaElementSource(audio);

                _trNormPreGain = _trAudioCtx.createGain();
                _trNormPreGain.gain.value = 4.0;  // +12 dB pre-boost lifts quiet calls

                _trNormCompressor = _trAudioCtx.createDynamicsCompressor();
                _trNormCompressor.threshold.value = -40;
                _trNormCompressor.knee.value       = 20;
                _trNormCompressor.ratio.value      = 12;
                _trNormCompressor.attack.value     = 0.003;
                _trNormCompressor.release.value    = 0.1;

                _trNormBypass = _trAudioCtx.createGain();
                _trNormBypass.gain.value = 1;

                _trMasterGain = _trAudioCtx.createGain();
                _trMasterGain.gain.value = parseInt(localStorage.getItem('trVolume') ?? '100') / 100;

                _trHPFilter = _trAudioCtx.createBiquadFilter();
                _trHPFilter.type = 'highpass';
                _trHPFilter.frequency.value = 300;
                _trHPFilter.Q.value = 0.7;

                _trLPFilter = _trAudioCtx.createBiquadFilter();
                _trLPFilter.type = 'lowpass';
                _trLPFilter.frequency.value = 3400;
                _trLPFilter.Q.value = 0.7;

                _trPresenceEQ = _trAudioCtx.createBiquadFilter();
                _trPresenceEQ.type = 'peaking';
                _trPresenceEQ.frequency.value = 2000;
                _trPresenceEQ.gain.value = 4;
                _trPresenceEQ.Q.value = 1.0;

                _trUpdateNormChain();
            } catch(e) {
                _trAudioCtx = null;
            }
        }

        function _trUpdateNormChain() {
            if (!_trAudioCtx || !_trAudioSrc) return;
            // Disconnect everything first
            [_trAudioSrc, _trNormPreGain, _trNormCompressor,
             _trNormBypass, _trHPFilter, _trLPFilter, _trPresenceEQ, _trMasterGain
            ].forEach(function(n) { if (n) try { n.disconnect(); } catch(e) {} });

            // Build chain: [preGain?] → [filters?] → [compressor?] → masterGain → dest
            // Use an array of active nodes and connect them in series.
            var chain = [];
            if (_trNormEnabled)   chain.push(_trNormPreGain);
            if (_trFilterEnabled) chain.push(_trHPFilter, _trLPFilter, _trPresenceEQ);
            if (_trNormEnabled)   chain.push(_trNormCompressor);
            if (chain.length === 0) chain.push(_trNormBypass);  // passthrough when both off

            _trAudioSrc.connect(chain[0]);
            for (var i = 0; i < chain.length - 1; i++) chain[i].connect(chain[i + 1]);
            chain[chain.length - 1].connect(_trMasterGain);
            _trMasterGain.connect(_trAudioCtx.destination);
        }

        function trToggleNorm() {
            _trNormEnabled = !_trNormEnabled;
            localStorage.setItem('trNormEnabled', _trNormEnabled);
            _trInitAudioChain();
            _trUpdateNormChain();
            _updateTrNormBtn();
        }

        function _updateTrNormBtn() {
            ['trNormBtn', 'trNormBtnOv'].forEach(function(id) {
                const btn = document.getElementById(id);
                if (!btn) return;
                btn.style.borderColor = _trNormEnabled ? '#0af' : '#444';
                btn.style.color       = _trNormEnabled ? '#0af' : '#aaa';
                btn.title = _trNormEnabled ? 'Level normalize ON — click to disable' : 'Level normalize OFF — click to enable';
            });
        }

        function trToggleFilter() {
            _trFilterEnabled = !_trFilterEnabled;
            localStorage.setItem('trFilterEnabled', _trFilterEnabled);
            _trInitAudioChain();
            _trUpdateNormChain();
            _updateTrFilterBtn();
        }

        function _updateTrFilterBtn() {
            ['trFilterBtn', 'trFilterBtnOv'].forEach(function(id) {
                const btn = document.getElementById(id);
                if (!btn) return;
                btn.style.borderColor = _trFilterEnabled ? '#0af' : '#444';
                btn.style.color       = _trFilterEnabled ? '#0af' : '#aaa';
                btn.title = _trFilterEnabled ? 'Voice filter ON — click to disable' : 'Voice filter OFF — click to enable';
            });
        }

        // ---- Scanner audio enable/disable ----
        function trToggleAudio() {
            _trAudioEnabled = !_trAudioEnabled;
            localStorage.setItem('trAudioEnabled', _trAudioEnabled);
            const audio = document.getElementById('trAudio');
            if (!_trAudioEnabled) {
                audio.pause();
                audio.src = '';
                _trQueue = [];
                _trPlaying = null;
                document.getElementById('trSection').classList.remove('tr-active');
                _updateTrQueueBadge();
            }
            _updateTrAudioBtn();
        }

        function _updateTrAudioBtn() {
            const playing = !!_trPlaying && _trAudioEnabled;
            ['mobBtnTrAudio', 'trAudioToggleOv'].forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;
                el.classList.toggle('active', _trAudioEnabled);
                el.classList.toggle('streaming', playing);
            });
            const mob = document.getElementById('mobBtnTrAudio');
            if (mob) mob.textContent = 'Trunk';
            const ov = document.getElementById('trAudioToggleOv');
            if (ov) ov.textContent = _trAudioEnabled ? '🔊 Enable' : '🔇 Muted';
            const row = document.getElementById('trSection');
            if (row) row.classList.toggle('audio-on', _trAudioEnabled);
        }

        // ---- System Lock ----
        function trLockSysToggle() {
            if (_trLockedSystem) {
                _trLockedSystem = null;
            } else {
                const target = _trPlaying || _trLastCall;
                if (!target) return;
                _trLockedSystem = target.system;
                _trQueue = _trQueue.filter(c => c.system === _trLockedSystem);
                _updateTrQueueBadge();
            }
            _updateTrLockUI();
        }

        function trLockTgToggle() {
            if (_trLockedTg) {
                _trLockedTg = null;
            } else {
                const target = _trPlaying || _trLastCall;
                if (!target) return;
                _trLockedTg = String(target.talkgroup);
                _trQueue = _trQueue.filter(c => String(c.talkgroup) === _trLockedTg);
                _updateTrQueueBadge();
            }
            _updateTrLockUI();
        }

        function _updateTrLockUI() {
            const sysBtn    = document.getElementById('trLockSysBtn');
            const tgBtn     = document.getElementById('trLockTgBtn');
            const sysBtnRow = document.getElementById('trLockSysBtnRow');
            const tgBtnRow  = document.getElementById('trLockTgBtnRow');
            const sysBadge  = document.getElementById('trLockedBadge');
            const tgBadge   = document.getElementById('trLockedTgBadge');
            const LOCK_ON  = {background:'#001a2a', borderColor:'#0066cc', color:'#4af'};
            const LOCK_OFF = {background:'#1a1a1a', borderColor:'#1a2a3a', color:'#4a7a9a'};
            if (sysBtn) {
                const s = _trLockedSystem ? LOCK_ON : LOCK_OFF;
                sysBtn.style.background  = s.background;
                sysBtn.style.borderColor = s.borderColor;
                sysBtn.style.color       = s.color;
                sysBtn.innerHTML = (_trLockedSystem ? '📡🔒' : '📡') + '<span class="btn-label"> Sys</span>';
            }
            if (sysBtnRow) {
                const s = _trLockedSystem ? LOCK_ON : LOCK_OFF;
                sysBtnRow.style.background  = s.background;
                sysBtnRow.style.borderColor = s.borderColor;
                sysBtnRow.style.color       = s.color;
                sysBtnRow.textContent = _trLockedSystem ? '📡🔒' : '📡';
            }
            if (tgBtn) {
                const s = _trLockedTg ? LOCK_ON : LOCK_OFF;
                tgBtn.style.background  = s.background;
                tgBtn.style.borderColor = s.borderColor;
                tgBtn.style.color       = s.color;
                tgBtn.innerHTML = (_trLockedTg ? '#🔒' : '#') + '<span class="btn-label"> TG</span>';
            }
            if (tgBtnRow) {
                const s = _trLockedTg ? LOCK_ON : LOCK_OFF;
                tgBtnRow.style.background  = s.background;
                tgBtnRow.style.borderColor = s.borderColor;
                tgBtnRow.style.color       = s.color;
                tgBtnRow.textContent = _trLockedTg ? '#🔒' : '#';
            }
            if (sysBadge) {
                sysBadge.style.display = _trLockedSystem ? '' : 'none';
                sysBadge.textContent   = _trLockedSystem
                    ? 'SYS: ' + (_trSystems[_trLockedSystem] || _trLockedSystem).toUpperCase() : '';
            }
            if (tgBadge) {
                tgBadge.style.display = _trLockedTg ? '' : 'none';
                tgBadge.textContent   = _trLockedTg
                    ? 'TG: ' + _trLockedTg : '';
            }
        }

        // ---- Pause / Resume ----
        function trPauseToggle() {
            _trPaused = !_trPaused;
            _updateTrPauseUI();
            if (!_trPaused) _trDequeue();  // drain queue on resume
        }

        function _updateTrPauseUI() {
            const label = _trPaused ? '▶ Resume' : '⏸ Pause';
            document.getElementById('trPauseBtnModal').innerHTML = label;
            document.getElementById('trPauseBtn').innerHTML = _trPaused
                ? '▶<span class="btn-label"> Resume</span>'
                : '⏸<span class="btn-label"> Pause</span>';
            document.getElementById('trPausedBadge').style.display = _trPaused ? '' : 'none';
            _updateTrQueueBadge();
        }

        function _updateTrQueueBadge() {
            // Modal badge (text)
            const el = document.getElementById('trQueueBadge');
            el.textContent = _trQueue.length ? _trQueue.length + ' queued' + (_trPaused ? ' (paused)' : '') : '';
            // Section row badge + footer badge (count number)
            const label = _trQueue.length ? '+' + _trQueue.length : '';
            ['trQueueCount', 'trQueueCountFt'].forEach(function(id) {
                const cnt = document.getElementById(id);
                if (!cnt) return;
                if (_trQueue.length) { cnt.textContent = label; cnt.style.display = ''; }
                else { cnt.style.display = 'none'; }
            });
        }

        // ---- Skip / Avoid ----
        var _trSkippedTimer = null;
        function trSkip() {
            const target = _trPlaying || _trLastCall;
            const audio = document.getElementById('trAudio');
            audio.pause();
            audio.src = '';
            _trPlaying = null;
            // Unduck immediately on skip; _trDequeue will re-duck if queue has more calls
            if (_trQueue.length === 0) _trSetDuck(false);
            _updateTrAudioBtn();
            // Skip only removes the currently playing call — queue stays intact
            // (Avoid is what purges future calls from the same channel)
            _updateTrQueueBadge();
            renderTrCalls();
            // Flash SKIPPED badge
            if (target) {
                const badge = document.getElementById('trSkippedBadge');
                badge.style.display = '';
                clearTimeout(_trSkippedTimer);
                _trSkippedTimer = setTimeout(() => { badge.style.display = 'none'; }, 2500);
            }
            setTimeout(_trDequeue, 300);
        }

        function trReplay() {
            const target = _trLastCall;
            if (!target) return;
            _playTrCall(target);
        }

        // Avoid cycle: indefinite → 30min → 60min → off
        var _TR_AVOID_LEVELS = ['indefinite', 30, 60];

        function _trAvoidState(key) {
            const v = _trDisabled[key];
            if (!v || v === true) return null;           // not avoided
            if (v === 'avoided') return 'indefinite';    // legacy indefinite
            if (typeof v === 'number') {
                return v > Date.now() ? v : null;        // timed: expiry ts or expired
            }
            return null;
        }

        function _trAvoidLevel(key) {
            return _trAvoidLevelMap[key] || 0;
        }

        function _trSetAvoid(key, level) {
            if (level === 0) {
                // Off — but keep disabled state if it was toggled via console
                if (_trDisabled[key] === true) return; // don't touch console-disabled
                delete _trDisabled[key];
                delete _trAvoidLevelMap[key];
            } else {
                const lvl = _TR_AVOID_LEVELS[level - 1];
                _trAvoidLevelMap[key] = level;
                _trDisabled[key] = lvl === 'indefinite' ? 'avoided' : Date.now() + lvl * 60 * 1000;
            }
            _saveTrDisabled();
        }

        function _fmtAvoidRemaining(expiry) {
            const ms = expiry - Date.now();
            if (ms <= 0) return null;
            const totalSec = Math.ceil(ms / 1000);
            const h = Math.floor(totalSec / 3600);
            const m = Math.floor((totalSec % 3600) / 60);
            const s = totalSec % 60;
            if (h > 0) return h + 'h ' + m + 'm';
            if (m > 0) return m + 'm ' + s + 's';
            return s + 's';
        }

        function _updateTrAvoidBtn() {
            const target = _trPlaying || _trLastCall;
            const labels = ['Avoid', '∞', '30m', '60m'];
            let label = 'Avoid';
            let timerText = null;
            if (target) {
                const key = _trKey(target);
                const lvl = _trAvoidLevel(key);
                label = lvl === 0 ? 'Avoid' : labels[lvl];
                const v = _trDisabled[key];
                if (typeof v === 'number' && v > Date.now()) {
                    timerText = _fmtAvoidRemaining(v);
                } else if (v === 'avoided') {
                    timerText = '∞';
                }
            }
            const s1 = document.getElementById('trAvoidBtnLabel');
            const s2 = document.getElementById('trAvoidBtnModalLabel');
            if (s1) s1.textContent = ' ' + label;
            if (s2) s2.textContent = label;
            const t1 = document.getElementById('trAvoidTimer');
            const t2 = document.getElementById('trAvoidTimerModal');
            if (t1) { t1.textContent = timerText || ''; t1.style.display = timerText ? '' : 'none'; }
            if (t2) { t2.textContent = timerText || ''; t2.style.display = timerText ? '' : 'none'; }
        }

        function trAvoid() {
            const target = _trPlaying || _trLastCall;
            if (!target) return;
            const key = _trKey(target);
            // Cycle to next level
            const cur = _trAvoidLevel(key);
            const next = (cur + 1) % (_TR_AVOID_LEVELS.length + 1);  // +1 for "off"
            _trSetAvoid(key, next);
            _updateTrAvoidBtn();
            if (next > 0) {
                // Purge queued calls and skip current
                _trQueue = _trQueue.filter(c => _trKey(c) !== key);
                _updateTrQueueBadge();
                renderTrConsole();
                trSkip();
            } else {
                renderTrConsole();
            }
        }

        // Tick: expire timed avoids + refresh countdown display every 30s
        setInterval(function _trAvoidTick() {
            let changed = false;
            const now = Date.now();
            for (const key of Object.keys(_trDisabled)) {
                const v = _trDisabled[key];
                if (typeof v === 'number' && v <= now) {
                    delete _trDisabled[key];
                    delete _trAvoidLevelMap[key];
                    changed = true;
                }
            }
            if (changed) _saveTrDisabled();
            // Always refresh display so countdowns stay current
            _updateTrAvoidBtn();
            renderTrConsole();
        }, 30000);

        // ---- Audio ducking ----
        function _trSetDuck(duck) {
            if (_trDucking === duck) return;
            _trDucking = duck;
            const tau = duck ? 0.05 : 0.15;  // 50 ms duck-in, 150 ms release

            function ramp(gainNode, ctx, target) {
                if (!gainNode || !ctx) return;
                const now = ctx.currentTime;
                gainNode.gain.cancelScheduledValues(now);
                gainNode.gain.setTargetAtTime(target, now, tau);
            }
            // DMR
            if (dvsp && dvsp.player && dvsp.player.gainNode && dvsp.player.audioCtx) {
                const base = parseInt(localStorage.getItem('rxVolume') ?? '100') / 100;
                ramp(dvsp.player.gainNode, dvsp.player.audioCtx, duck ? base * TR_DUCK_LEVEL : base);
            }
            // AllStar
            if (asPlayer && asPlayer._wp && asPlayer._wp.gainNode && asPlayer._wp.audioCtx) {
                const base = parseInt(localStorage.getItem('asVolume') ?? '100') / 100;
                ramp(asPlayer._wp.gainNode, asPlayer._wp.audioCtx, duck ? base * TR_DUCK_LEVEL : base);
            }
            // SDR
            if (_sdrGainNode && _sdrCtx) {
                ramp(_sdrGainNode, _sdrCtx, duck ? (_sdrVolume / 100) * TR_DUCK_LEVEL : _sdrVolume / 100);
            }
            // YSF
            if (_ysfPlayer && _ysfPlayer.gainNode && _ysfPlayer.audioCtx) {
                ramp(_ysfPlayer.gainNode, _ysfPlayer.audioCtx, duck ? (_ysfVolume / 100) * TR_DUCK_LEVEL : _ysfVolume / 100);
            }
        }

        // ---- Playback queue ----
        function _trEnqueue(call) {
            if (!call.audio) return;
            if (_isTrDisabled(call)) return;
            if (_trLockedSystem && call.system !== _trLockedSystem) return;
            if (_trLockedTg && String(call.talkgroup) !== _trLockedTg) return;
            // Insert in start_time order so calls play chronologically.
            // On a busy trunked system multiple channels record in parallel;
            // uploads arrive in completion order which may not match air order.
            const ts = call.start_time || 0;
            let i = _trQueue.length;
            while (i > 0 && (_trQueue[i - 1].start_time || 0) > ts) i--;
            _trQueue.splice(i, 0, call);
            _updateTrQueueBadge();
            if (!_trPlaying && !_trPaused) {
                // When the queue transitions from empty to non-empty, hold for
                // TR_BATCH_WINDOW_MS before playing.  Trunked systems record
                // multiple channels in parallel; shorter calls finish and upload
                // first even if they started later.  The window lets out-of-order
                // arrivals sort themselves in before playback begins.
                // If a call arrives while already playing or while the timer is
                // pending, the insertion-sort above has already placed it correctly.
                if (_trBatchTimer === null) {
                    _trBatchTimer = setTimeout(function() {
                        _trBatchTimer = null;
                        _trDequeue();
                    }, TR_BATCH_WINDOW_MS);
                }
            }
        }

        function _trDequeue() {
            if (_trBatchTimer !== null) { clearTimeout(_trBatchTimer); _trBatchTimer = null; }
            if (_trPaused || _trQueue.length === 0) return;
            // Drain any queued calls that don't match locks
            while (_trQueue.length && (
                (_trLockedSystem && _trQueue[0].system !== _trLockedSystem) ||
                (_trLockedTg     && String(_trQueue[0].talkgroup) !== _trLockedTg)
            )) _trQueue.shift();
            if (_trQueue.length === 0) { _updateTrQueueBadge(); return; }
            const call = _trQueue.shift();
            _updateTrQueueBadge();
            _trStartPlay(call);
        }

        function _trStartPlay(call) {
            _trPlaying = call;
            _trLastCall = call;
            _trSetDuck(true);
            document.getElementById('trSkippedBadge').style.display = 'none';
            clearTimeout(_trSkippedTimer);
            _updateTrAvoidBtn();
            renderTrCalls();
            const audio = document.getElementById('trAudio');
            _trInitAudioChain();
            if (_trAudioCtx && _trAudioCtx.state === 'suspended') _trAudioCtx.resume();
            const vol = parseInt(localStorage.getItem('trVolume') ?? '100');
            audio.volume = vol / 100;
            audio.src = '/api/tr/audio/' + encodeURIComponent(call.audio);
            audio.play().catch(() => {});
            _updateTrAudioBtn();

            const tgLabel = call.talkgroup_label || call.talkgroup_tag || ('TG ' + call.talkgroup);
            const sys     = _trSystems[call.system] || call.system || '';

            // Status bar — show what's actually playing
            document.getElementById('trSection').classList.add('tr-active');
            if (typeof setVolBarSrc === 'function') setVolBarSrc('tr');
            document.getElementById('trSystemBadge').textContent = sys.toUpperCase() || '--';
            const callTime = call.start_time
                ? new Date(call.start_time * 1000).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'})
                : '';
            const trTimeBadgeEl = document.getElementById('trTimeBadge');
            if (trTimeBadgeEl) trTimeBadgeEl.textContent = callTime;
            document.getElementById('trTgBadge').innerHTML =
                escHtml(tgLabel) + ' <span style="font-size:11px;color:#aaa;font-weight:normal;">' + call.talkgroup + '</span>';
            const errBadge = document.getElementById('trErrBadge');
            if (errBadge) {
                if (call.error_count > 0) {
                    errBadge.textContent  = 'Err:' + call.error_count;
                    errBadge.style.cssText = 'display:inline;color:#f88;font-size:10px;';
                } else {
                    errBadge.style.display = 'none';
                }
            }

            // Modal now-playing label
            document.getElementById('trNowPlaying').textContent =
                sys + ' · ' + tgLabel + (call.talkgroup_group ? ' · ' + call.talkgroup_group : '');
        }

        // Wire audio ended event
        document.getElementById('trAudio').addEventListener('ended', function() {
            document.getElementById('trSection').classList.remove('tr-active');
            const _trTimeClear = document.getElementById('trTimeBadge');
            if (_trTimeClear) _trTimeClear.textContent = '';
            _trLastCall = _trPlaying || _trLastCall;
            _trPlaying = null;
            // Only unduck if the queue is empty — if another call is about to play,
            // _trDequeue → _trStartPlay will keep ducking without a gap.
            if (_trQueue.length === 0) _trSetDuck(false);
            _updateTrAudioBtn();
            renderTrCalls();
            // Status bar badges intentionally left showing the last played call
            setTimeout(_trDequeue, TR_INTER_CALL_MS);
        });

        // ---- Incoming call ----
        function _onTrCall(call) {
            const callTs = call.start_time || 0;
            // Flag calls that arrive well after their chronological slot — these
            // are long recordings that finished late (upload happens at call end).
            if (_trHighWaterMark && callTs < _trHighWaterMark - 30) {
                call._lateArrival = true;
            }
            if (callTs > _trHighWaterMark) _trHighWaterMark = callTs;
            // Sorted insert into display list (newest first)
            let si = 0;
            while (si < _trCalls.length && (_trCalls[si].start_time || 0) >= callTs) si++;
            _trCalls.splice(si, 0, call);
            if (_trCalls.length > 200) _trCalls.pop();

            if (call.system && !_trSystems[call.system]) {
                _trSystems[call.system] = call.system_label || call.system;
                _rebuildSystemFilter();
                _rebuildConsoleSystemSelect();
            }

            _trSystemFilterChanged();  // refresh TG dropdown with new call's TG

            if (_trAutoplay && _trAudioEnabled) _trEnqueue(call);
        }

        // ---- Trunk modal strip sync ----
        var _trModalInterval = null;

        function _syncTrModalControls() {
            var tg  = (document.getElementById('trTgBadge')||{}).textContent||'--';
            var sys = (document.getElementById('trSystemBadge')||{}).textContent||'';
            var paused   = document.getElementById('trPausedBadge');
            var locked   = document.getElementById('trLockedBadge');
            var lockedTg = document.getElementById('trLockedTgBadge');

            var mTg  = document.getElementById('trModalTg');
            var mSys = document.getElementById('trModalSys');
            var mPausedBadge   = document.getElementById('trModalPausedBadge');
            var mLockedBadge   = document.getElementById('trModalLockedBadge');
            var mLockedTgBadge = document.getElementById('trModalLockedTgBadge');

            if (mTg)  mTg.textContent  = tg;
            if (mSys) mSys.textContent = sys;
            if (mPausedBadge && paused)     mPausedBadge.style.display   = paused.style.display   === 'none' ? 'none' : '';
            if (mLockedBadge && locked)     mLockedBadge.style.display   = locked.style.display   === 'none' ? 'none' : '';
            if (mLockedTgBadge && lockedTg) mLockedTgBadge.style.display = lockedTg.style.display === 'none' ? 'none' : '';
        }


        // ---- Modals ----
        function openTrModal() {
            document.getElementById('trModal').style.display = 'flex';
            const v = parseInt(localStorage.getItem('trVolume') ?? '100');
            setTrVolume(v);
            _updateTrPauseUI();
            _updateTrNormBtn();
            _trSystemFilterChanged();  // populate TG dropdown on open
            _syncTrModalControls();
            _trModalInterval = setInterval(_syncTrModalControls, 1000);
        }
        function closeTrModal() {
            document.getElementById('trModal').style.display = 'none';
            if (_trModalInterval) { clearInterval(_trModalInterval); _trModalInterval = null; }
        }
        function closeTrModalIfBackdrop(e) { if (e.target===document.getElementById('trModal')) closeTrModal(); }

        // TG Console modal
        function openTrConsoleModal() {
            document.getElementById('trConsoleModal').style.display = 'flex';
            _rebuildConsoleSystemSelect();
            renderTrConsole();
        }
        function closeTrConsoleModal() { document.getElementById('trConsoleModal').style.display = 'none'; }
        function closeTrConsoleModalIfBackdrop(e) { if (e.target===document.getElementById('trConsoleModal')) closeTrConsoleModal(); }

        function _rebuildConsoleSystemSelect() {
            const sel = document.getElementById('trConsoleSystem');
            const cur = sel.value;
            while (sel.options.length > 1) sel.remove(1);
            Object.entries(_trSystems).forEach(([k,v]) => {
                const o = document.createElement('option');
                o.value = k; o.textContent = v; sel.appendChild(o);
            });
            sel.value = cur;
        }

        async function renderTrConsole() {
            const sys    = document.getElementById('trConsoleSystem').value;
            const filter = document.getElementById('trConsoleFilter').value;
            const el     = document.getElementById('trConsoleGrid');

            // Fetch TG list for selected system(s)
            const systems = sys ? [sys] : Object.keys(_trSystems);
            if (!systems.length) {
                el.innerHTML = '<div class="qt-empty">No talkgroups known yet</div>';
                return;
            }

            // Load missing TG data from server
            for (const s of systems) {
                if (!_trConsoleTgs[s]) {
                    try {
                        const r = await fetch('/api/tr/talkgroups/' + encodeURIComponent(s));
                        _trConsoleTgs[s] = await r.json();
                    } catch(e) { _trConsoleTgs[s] = []; }
                }
            }

            let html = '';
            for (const s of systems) {
                const tgs = _trConsoleTgs[s] || [];
                if (!tgs.length) continue;
                // Group by group label
                const groups = {};
                tgs.forEach(tg => {
                    const g = tg.group || 'Ungrouped';
                    (groups[g] = groups[g] || []).push(tg);
                });
                const sysLabel = escHtml(_trSystems[s] || s);
                if (systems.length > 1)
                    html += `<div style="font-size:11px;color:#4fc3f7;font-weight:bold;margin:8px 0 4px;">${sysLabel}</div>`;
                for (const [grp, items] of Object.entries(groups)) {
                    html += `<div class="tr-console-group">
                        <div class="tr-console-group-label">${escHtml(grp)}</div>
                        <div class="tr-console-buttons">`;
                    items.forEach(tg => {
                        const key   = s + ':' + tg.id;
                        const state = _trDisabled[key];
                        const isDisabled = !!state;
                        if (filter === 'active'   &&  isDisabled) return;
                        if (filter === 'disabled' && !isDisabled) return;
                        const isTimedAvoid = typeof state === 'number' && state > Date.now();
                        const cls   = state === 'avoided' ? 'avoided'
                                    : isTimedAvoid        ? 'avoided-timed'
                                    : state               ? 'disabled' : '';
                        const name = tg.label || tg.description || tg.tag || '';
                        const sub  = tg.group || tg.tag || '';
                        const avoidSub = isTimedAvoid ? ('🚫 ' + (_fmtAvoidRemaining(state) || ''))
                                       : state === 'avoided' ? '🚫 ∞' : '';
                        html += `<button class="tr-tg-btn ${cls}" onclick="trToggleTg('${escHtml(s)}',${tg.id})"
                                    title="TG ${tg.id}${name ? ' · ' + name : ''}${sub ? ' [' + sub + ']' : ''}">
                            <span class="tr-tg-btn-name">${escHtml(name || ('TG ' + tg.id))}</span>
                            <span class="tr-tg-btn-num">${avoidSub || ('TG ' + tg.id + (sub ? ' · ' + escHtml(sub) : ''))}</span>
                        </button>`;
                    });
                    html += `</div></div>`;
                }
            }
            el.innerHTML = html || '<div class="qt-empty">No talkgroups known yet — import a CSV or wait for calls</div>';
        }

        function trToggleTg(sys, tgId) {
            const key = sys + ':' + tgId;
            if (_trDisabled[key]) {
                delete _trDisabled[key];
            } else {
                _trDisabled[key] = true;
                // Purge queued calls for this TG
                _trQueue = _trQueue.filter(c => !(c.system === sys && c.talkgroup === tgId));
                _updateTrQueueBadge();
            }
            _saveTrDisabled();
            renderTrConsole();
        }

        function trConsoleEnableAll() {
            const sys = document.getElementById('trConsoleSystem').value;
            const systems = sys ? [sys] : Object.keys(_trSystems);
            systems.forEach(s => {
                Object.keys(_trDisabled).filter(k => k.startsWith(s + ':')).forEach(k => delete _trDisabled[k]);
            });
            _saveTrDisabled();
            renderTrConsole();
        }

        function trConsoleDisableAll() {
            const sys = document.getElementById('trConsoleSystem').value;
            const systems = sys ? [sys] : Object.keys(_trSystems);
            systems.forEach(s => {
                (_trConsoleTgs[s] || []).forEach(tg => { _trDisabled[s + ':' + tg.id] = true; });
            });
            _saveTrDisabled();
            _trQueue = [];
            _updateTrQueueBadge();
            renderTrConsole();
        }

        // TG Import modal
        var _trImportFile = null;

        function openTrImportModal() {
            document.getElementById('trImportModal').style.display = 'flex';
            _populateTrImportSystems();
            _loadTrTgSummary();
        }
        function closeTrImportModal() { document.getElementById('trImportModal').style.display = 'none'; }
        function closeTrImportModalIfBackdrop(e) { if (e.target===document.getElementById('trImportModal')) closeTrImportModal(); }

        function _populateTrImportSystems() {
            const dl = document.getElementById('trImportSystemList');
            dl.innerHTML = '';
            Object.keys(_trSystems).forEach(k => {
                const opt = document.createElement('option');
                opt.value = k; opt.label = _trSystems[k] || k;
                dl.appendChild(opt);
            });
        }

        function onTrImportFileChosen() {
            const input = document.getElementById('trImportFile');
            _trImportFile = input.files[0] || null;
            document.getElementById('trImportFileName').textContent =
                _trImportFile ? _trImportFile.name : 'No file chosen';
        }

        async function doTrImport() {
            const sys = document.getElementById('trImportSystem').value.trim();
            if (!sys) { alert('Enter the system short name (e.g. lcraboerne)'); return; }
            if (!_trImportFile) { alert('Choose a CSV file first'); return; }
            const fd = new FormData();
            fd.append('file', _trImportFile);
            try {
                const r = await fetch('/api/tr/talkgroups/' + encodeURIComponent(sys), {method: 'POST', body: fd});
                const d = await r.json();
                log(d.message, d.ok ? 'ok' : 'error');
                if (d.ok) {
                    _trImportFile = null;
                    document.getElementById('trImportFile').value = '';
                    document.getElementById('trImportFileName').textContent = 'No file chosen';
                    delete _trConsoleTgs[sys];  // force console reload
                    _loadTrTgSummary();
                }
            } catch(e) { log('TG import error: ' + e, 'error'); }
        }

        async function _loadTrTgSummary() {
            try {
                const r = await fetch('/api/tr/talkgroups');
                const systems = await r.json();
                const el = document.getElementById('trTgSummary');
                if (!systems.length) {
                    el.innerHTML = '<div class="qt-empty">No talkgroup data loaded</div>';
                    return;
                }
                el.innerHTML = systems.map(s =>
                    `<div class="qt-fav-row">
                        <span class="qt-fav-label">${escHtml(s.label)} <span style="color:#888;font-size:10px;">${escHtml(s.short_name)}</span></span>
                        <span style="font-size:11px;color:#4fc3f7;white-space:nowrap;">${s.count} TGs</span>
                     </div>`
                ).join('');
            } catch(e) { console.error('_loadTrTgSummary:', e); }
        }

        async function _fetchTrCalls() {
            try {
                const [callsR, sysR] = await Promise.all([
                    fetch('/api/tr/calls'),
                    fetch('/api/tr/systems'),
                ]);
                _trCalls  = await callsR.json();
                _trHighWaterMark = _trCalls.length ? (_trCalls[0].start_time || 0) : 0;
                const sysList = await sysR.json();
                sysList.forEach(s => { _trSystems[s.short_name] = s.label; });
                _rebuildSystemFilter();
                _rebuildConsoleSystemSelect();
                _trSystemFilterChanged();
            } catch(e) { console.error('_fetchTrCalls:', e); }
        }

        function _rebuildSystemFilter() {
            const sel = document.getElementById('trSystemFilter');
            const cur = sel.value;
            while (sel.options.length > 1) sel.remove(1);
            Object.entries(_trSystems).forEach(([k,v]) => {
                const opt = document.createElement('option');
                opt.value = k; opt.textContent = v; sel.appendChild(opt);
            });
            sel.value = cur;
        }

        // Manual play from call log (bypasses queue, plays immediately)
        function _playTrCallById(id) {
            const call = _trCalls.find(c => String(c.id) === String(id));
            if (call) _playTrCall(call);
        }

        function _playTrCall(call) {
            if (!call.audio) return;
            const sysFilter = document.getElementById('trSystemFilter').value;
            const tgFilter  = document.getElementById('trTgFilter').value;
            const visible = _trCalls.filter(c =>
                (!sysFilter || c.system === sysFilter) &&
                (!tgFilter  || String(c.talkgroup) === tgFilter)
            );
            const idx = visible.findIndex(c => c.id === call.id);
            // Queue calls newer than the clicked one (lower indices), oldest-first
            _trQueue = (idx > 0 ? visible.slice(0, idx).reverse() : [])
                .filter(c => c.audio && !_isTrDisabled(c));
            _updateTrQueueBadge();
            _trStartPlay(call);
        }

        function _trSystemFilterChanged() {
            // Repopulate TG filter for the selected system, then re-render
            const sys = document.getElementById('trSystemFilter').value;
            const tgSel = document.getElementById('trTgFilter');
            const prevTg = tgSel.value;
            // Collect TGs from current call history for this system
            const tgMap = {};
            _trCalls.filter(c => !sys || c.system === sys).forEach(c => {
                if (c.talkgroup != null) {
                    const label = c.talkgroup_label || c.talkgroup_tag || ('TG ' + c.talkgroup);
                    tgMap[c.talkgroup] = label;
                }
            });
            const opts = ['<option value="">All TGs</option>'];
            Object.keys(tgMap).sort((a,b) => tgMap[a].localeCompare(tgMap[b])).forEach(id => {
                const sel = String(id) === prevTg ? ' selected' : '';
                opts.push(`<option value="${escHtml(String(id))}"${sel}>${escHtml(tgMap[id])} (${id})</option>`);
            });
            tgSel.innerHTML = opts.join('');
            renderTrCalls();
        }

        function renderTrCalls() {
            const filter  = document.getElementById('trSystemFilter').value;
            const tgFilter = document.getElementById('trTgFilter').value;
            const el      = document.getElementById('trCallLog');
            const visible = _trCalls.filter(c =>
                (!filter || c.system === filter) &&
                (!tgFilter || String(c.talkgroup) === tgFilter)
            );
            if (!visible.length) {
                el.innerHTML = '<div class="qt-empty">No calls received yet</div>';
                return;
            }
            el.innerHTML = visible.map(c => {
                const tgLabel  = c.talkgroup_label || c.talkgroup_tag || ('TG ' + c.talkgroup);
                const sub      = [c.talkgroup_description, c.talkgroup_group].filter(Boolean).join(' · ') || ('TG ' + c.talkgroup);
                const dur      = c.call_length ? c.call_length + 's' : '';
                const freq     = c.freq ? (c.freq / 1e6).toFixed(4) + ' MHz' : '';
                const ts       = new Date(c.start_time * 1000).toLocaleTimeString();
                const emerg    = c.emergency ? '<span class="tr-emerg-tag">EMERG</span>' : '';
                const late     = c._lateArrival ? '<span class="tr-late-tag">⚠ late</span>' : '';
                const playing  = (_trPlaying && _trPlaying.id === c.id) ? ' playing' : '';
                const disabled = _isTrDisabled(c) ? ' style="opacity:0.35"' : '';
                const sys      = escHtml(_trSystems[c.system] || c.system || '');
                return `<div class="tr-call-row${c.emergency ? ' emergency' : ''}${playing}"${disabled} data-callid="${escHtml(String(c.id))}" onclick="_playTrCallById(this.dataset.callid)">
                    <div class="tr-sys-badge">${escHtml(sys)}</div>
                    <div class="tr-call-info">
                        <div class="tr-tg-name">${escHtml(tgLabel)}${emerg}${late}</div>
                        <div class="tr-tg-sub">${escHtml(sub)}</div>
                    </div>
                    <div class="tr-call-meta">${escHtml(ts)}<br>${escHtml(dur)}${dur && freq ? ' · ' : ''}${escHtml(freq)}</div>
                </div>`;
            }).join('');
        }

        connectSSE();
        setInterval(pollStatus, 5000);
        pollStatus();
        applyStoredVolume();
        applyStoredFilters();
        _fetchTrCalls();
        _initSdr();
        fetch('/api/sdr/state').then(r=>r.json()).then(_onSdrState).catch(()=>{});
        _initYsf();
        _initYsfPanel();

        // ---- Bandwidth widget ----
        function _fmtBw(bps) {
            if (bps >= 1e6)       return (bps / 1e6).toFixed(1) + ' MB/s';
            else if (bps >= 1e3)  return (bps / 1e3).toFixed(0) + ' KB/s';
            else                  return Math.round(bps) + ' B/s';
        }
        function _pollBw() {
            fetch('/api/stats/bw').then(r => r.json()).then(d => {
                document.getElementById('bwRx').textContent = _fmtBw(d.rx || 0);
                document.getElementById('bwTx').textContent = _fmtBw(d.tx || 0);
            }).catch(() => {});
        }
        _pollBw();
        setInterval(_pollBw, 2000);

        log('Dispatcher ready', 'ok');
        // Populate device list on load (labels appear only after mic permission granted via Test or PTT)
        populateMicDevices().catch(() => {});
        _wirePTTButton('btnPTT');
        _wirePTTButton('mobBtnPTT');
        _wirePTTButton('btnPTTOv');
        // Pre-load AllStar favorites so labels are available for the first status render
        loadAsFavorites().catch(() => {});
        // Auto-connect to the configured Allstar node
        pollAllstarStatus().then(() => {
            const btn = document.getElementById('btnAsConnect');
            if (btn && !btn.disabled) allstarConnect();
        });

    /* ========= UNIFIED UI ========= */
    (function() {

        /* ---- PILL MUTE TOGGLES ---- */
        window.pillToggle = function(src) {
            switch(src) {
                case 'dmr': toggleMonitor();       break;
                case 'as':  toggleAllstarAudio();  break;
                case 'tr':  trToggleAudio();       break;
                case 'sdr': sdrToggleAudio();      break;
                case 'ysf': ysfToggleAudio();      break;
            }
            // pill state syncs back via MutationObserver watching audio-on class
        };

        window.updatePills = function() {
            var rowMap = {
                dmr: document.getElementById('dmrSection'),
                as:  document.getElementById('asSidebarSection'),
                tr:  document.getElementById('trSection'),
                sdr: document.getElementById('sdrSection'),
                ysf: document.getElementById('ysfSection')
            };
            for (var src in rowMap) {
                var row  = rowMap[src];
                var pill = document.getElementById('pill-' + src);
                if (!row || !pill) continue;
                var audioOn = row.classList.contains('audio-on');
                var rx = row.classList.contains('rx-active') ||
                         row.classList.contains('tr-active') ||
                         row.classList.contains('as-rx');
                pill.className = 'uni-pill';
                if (!audioOn)    pill.classList.add('p-muted');
                else if (rx)     pill.classList.add('p-rx');
                else             pill.classList.add('p-on');
            }
        };

        /* ---- ACTIVE NOW SECTION ---- */
        var _anTimers = {};

        function anFmt(secs) {
            return Math.floor(secs/60) + ':' + String(Math.floor(secs%60)).padStart(2,'0');
        }

        function anInfo(src) {
            switch(src) {
                case 'dmr': {
                    var call = (document.getElementById('dmrActiveCall') || {}).textContent || '';
                    var mode = (document.getElementById('modeValue')    || {}).textContent || 'DMR';
                    var tg   = (document.getElementById('tgValue')      || {}).textContent || '';
                    var tgn  = (document.getElementById('tgValueName')  || {}).textContent || '';
                    return { label:'DMR', main: call || 'Active',
                             sub: mode + (tg?' · TG '+tg:'') + (tgn?' '+tgn:'') };
                }
                case 'tr': {
                    var tg = (document.getElementById('trTgBadge')     || {}).textContent || '';
                    var sy = (document.getElementById('trSystemBadge') || {}).textContent || '';
                    return { label:'Trunk', main: tg || 'Active', sub: sy };
                }
                case 'as': {
                    var nd = (document.getElementById('asDirectLinkNode') || {}).textContent || '';
                    return { label:'AS', main: nd ? 'Node ' + nd : 'Active', sub: 'Allstar' };
                }
                case 'sdr': {
                    var fr = (document.getElementById('sdrFreqBadge')  || {}).textContent || '';
                    var lb = (document.getElementById('sdrLabelBadge') || {}).textContent || '';
                    return { label:'SDR', main: fr ? fr + ' MHz' : 'Active', sub: lb };
                }
                case 'ysf': {
                    var rf = (document.getElementById('ysfReflectorBadge') || {}).textContent || '';
                    return { label:'YSF', main: rf || 'Active', sub: 'YSF Reflector' };
                }
            }
            return { label: src.toUpperCase(), main:'Active', sub:'' };
        }

        function anUpdate(src, active) {
            var el = document.getElementById('an-card-' + src);
            if (active && !el) {
                var info = anInfo(src);
                var card = document.createElement('div');
                card.id = 'an-card-' + src;
                card.className = 'an-card an-' + src;
                card.innerHTML =
                    '<span class="an-badge b-' + src + '">' + info.label + '</span>' +
                    '<div class="an-info">' +
                        '<div class="an-main" id="an-main-' + src + '">' + info.main + '</div>' +
                        '<div class="an-sub"  id="an-sub-'  + src + '">' + info.sub  + '</div>' +
                    '</div>' +
                    '<div class="an-dur' + (src==='tr'?' an-tr':'') + '" id="an-dur-' + src + '">0:00</div>';
                document.getElementById('an-cards').appendChild(card);
                var t0 = Date.now();
                _anTimers[src] = setInterval(function() {
                    var d = document.getElementById('an-dur-' + src);
                    if (d) d.textContent = anFmt((Date.now() - t0) / 1000);
                }, 1000);
                anSyncWrap();
                setVolBarSrc(src);
            } else if (!active && el) {
                clearInterval(_anTimers[src]);
                delete _anTimers[src];
                el.remove();
                anSyncWrap();
            } else if (active && el) {
                var info = anInfo(src);
                var m = document.getElementById('an-main-' + src);
                var s = document.getElementById('an-sub-'  + src);
                if (m) m.textContent = info.main;
                if (s) s.textContent = info.sub;
            }
        }

        function anSyncWrap() {
            var w = document.getElementById('activeNowWrap');
            if (!w) return;
            var hasCards = document.getElementById('an-cards').children.length > 0;
            if (hasCards) w.classList.add('has-cards');
            else          w.classList.remove('has-cards');
        }

        var _rowSrcMap = {
            dmrSection:       { src: 'dmr', cls: 'rx-active' },
            asSidebarSection: { src: 'as',  cls: 'as-rx'     },
            trSection:        { src: 'tr',  cls: 'tr-active'  },
            sdrSection:       { src: 'sdr', cls: 'rx-active' },
            ysfSection:       { src: 'ysf', cls: 'rx-active' }
        };
        var _rowActive = {};

        function watchRows() {
            for (var rowId in _rowSrcMap) {
                (function(rowId) {
                    var info = _rowSrcMap[rowId];
                    var row  = document.getElementById(rowId);
                    if (!row) return;
                    _rowActive[rowId] = row.classList.contains(info.cls);
                    var obs = new MutationObserver(function() {
                        var now = row.classList.contains(info.cls);
                        if (now !== _rowActive[rowId]) {
                            _rowActive[rowId] = now;
                            if (now) setVolBarSrc(info.src);
                        }
                        updatePills();
                    });
                    obs.observe(row, { attributes: true, attributeFilter: ['class'] });
                })(rowId);
            }
        }

        /* ---- BOTTOM VOL BAR ---- */
        var _volBarActive = 'dmr';
        var _volBarMap = {
            dmr: { slider: 'volSlider',     pct: 'volDisplay',     fn: 'setVolume'        },
            as:  { slider: 'asVolSlider',   pct: 'asVolDisplay',   fn: 'setAllstarVolume' },
            tr:  { slider: 'trVolSliderOv', pct: 'trVolDisplayOv', fn: 'setTrVolumeOv'   },
            sdr: { slider: 'sdrVolSliderOv',pct: 'sdrVolDisplayOv',fn: 'sdrSetVolume'     },
            ysf: { slider: 'ysfVolSliderOv',pct: 'ysfVolDisplayOv',fn: 'ysfSetVolume'     }
        };

        var _volBarRowIds = { dmr: 'dmrSection', as: 'asSidebarSection', tr: 'trSection', sdr: 'sdrSection', ysf: 'ysfSection' };

        window.setVolBarSrc = function(src) {
            if (!_volBarMap[src]) return;
            // Don't follow a source that is muted / not monitored
            var row = document.getElementById(_volBarRowIds[src] || '');
            if (row && !row.classList.contains('audio-on')) return;
            _volBarActive = src;
            var srcEl = document.getElementById('uni-vol-src');
            var slEl  = document.getElementById('uni-vol-slider');
            var pctEl = document.getElementById('uni-vol-pct');
            if (srcEl) {
                srcEl.textContent = src === 'as' ? 'AS' : src.toUpperCase();
                srcEl.className = 'uni-vol-src b-' + src;
            }
            var m = _volBarMap[src];
            var origSlider = document.getElementById(m.slider);
            var origPct    = document.getElementById(m.pct);
            if (origSlider && slEl)  slEl.value = origSlider.value;
            if (origPct    && pctEl) pctEl.textContent = origPct.textContent;
        };

        window.volBarChange = function(val) {
            var pctEl = document.getElementById('uni-vol-pct');
            var m = _volBarMap[_volBarActive];
            if (!m) return;
            var origSlider = document.getElementById(m.slider);
            var origPct    = document.getElementById(m.pct);
            if (origSlider) origSlider.value = val;
            if (pctEl)      pctEl.textContent = val + '%';
            if (origPct)    origPct.textContent = val + '%';
            if (typeof window[m.fn] === 'function') window[m.fn](val);
        };

        document.addEventListener('DOMContentLoaded', function() {
            watchRows();
            updatePills();
            setVolBarSrc('dmr');
        });

    })();

    /* ---- ACTIVITY LOG + FOOTER IIFE ---- */
    (function() {
        var LOG_MAX = 150;
        var _log = [];
        var _logEl = null;
        var _hasEntries = false;
        var _srcLabel = { dmr: 'DMR', as: 'AS', tr: 'TRUNK', sdr: 'SDR', ysf: 'YSF' };
        var _srcRow   = { dmr: 'dmrSection', as: 'asSidebarSection', tr: 'trSection', sdr: 'sdrSection', ysf: 'ysfSection' };

        function srcEnabled(src) {
            var row = document.getElementById(_srcRow[src]);
            return row && row.classList.contains('audio-on');
        }

        function ts() {
            var d = new Date();
            return d.toTimeString().slice(0, 8);
        }

        function escH(s) {
            return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        }

        function addEntry(src, text, extra) {
            if (!_logEl) _logEl = document.getElementById('actLogEntries');
            _log.unshift({ t: ts(), src: src, text: escH(text), extra: escH(extra || '') });
            if (_log.length > LOG_MAX) _log.pop();
            _hasEntries = true;
            renderLog();
        }
        window.addLogEntry = addEntry;

        function renderLog() {
            if (!_logEl) return;
            var html = '';
            _log.forEach(function(e) {
                html += '<div class="log-entry">' +
                    '<span class="log-ts">' + e.t + '</span>' +
                    '<span class="log-src b-' + e.src + '">' + (_srcLabel[e.src] || e.src.toUpperCase()) + '</span>' +
                    '<span class="log-text">' + e.text + '</span>' +
                    (e.extra ? '<span class="log-extra">' + e.extra + '</span>' : '') +
                    '</div>';
            });
            _logEl.innerHTML = html || '<div class="log-empty">Waiting for activity…</div>';
        }

        function updateClock() {
            var el = document.getElementById('actLogTime');
            if (el) el.textContent = ts();
        }
        setInterval(updateClock, 1000);

        /* Watch DMR tx call */
        var _dmrCall = '';
        function watchDmrTx() {
            var el = document.getElementById('dmrActiveCall');
            if (!el) return;
            new MutationObserver(function() {
                var call = el.textContent.trim();
                if (call && call !== _dmrCall) {
                    _dmrCall = call;
                    if (srcEnabled('dmr')) {
                        var mode = (document.getElementById('modeValue') || {}).textContent || '';
                        var tg   = (document.getElementById('tgValue')   || {}).textContent || '';
                        var tgn  = (document.getElementById('tgValueName') || {}).textContent || '';
                        addEntry('dmr',
                            call + (tg ? ' · TG ' + tg : '') + (tgn ? ' – ' + tgn : ''),
                            mode);
                    }
                } else if (!call) { _dmrCall = ''; }
            }).observe(el, { childList: true, characterData: true, subtree: true });
        }

        /* Watch Trunk — trigger on tr-active class being set, then read the badge */
        var _trTg = '';
        function watchTrTg() {
            var row = document.getElementById('trSection');
            if (!row) return;
            new MutationObserver(function() {
                var active = row.classList.contains('tr-active');
                if (active) {
                    var tg = (document.getElementById('trTgBadge') || {}).textContent.trim();
                    if (tg && tg !== '--' && tg !== _trTg) {
                        _trTg = tg;
                        if (srcEnabled('tr')) {
                            var sys      = (document.getElementById('trSystemBadge') || {}).textContent || '';
                            var callTime = (document.getElementById('trTimeBadge')   || {}).textContent.trim();
                            addEntry('tr', (sys && sys !== '--' ? sys + ' · ' : '') + tg, callTime || '');
                        }
                    }
                } else { _trTg = ''; }
            }).observe(row, { attributes: true, attributeFilter: ['class'] });
        }

        /* Watch SDR — trigger on rx-active class being set, then read the badge */
        var _sdrFreq = '';
        function watchSdrFreq() {
            var row = document.getElementById('sdrSection');
            if (!row) return;
            new MutationObserver(function() {
                var active = row.classList.contains('rx-active');
                if (active) {
                    var freq = (document.getElementById('sdrFreqBadge') || {}).textContent.trim();
                    if (freq && freq !== '--' && freq !== _sdrFreq) {
                        _sdrFreq = freq;
                        if (srcEnabled('sdr')) {
                            var label = (document.getElementById('sdrLabelBadge') || {}).textContent || '';
                            addEntry('sdr', freq + (label ? ' – ' + label : ''));
                        }
                    }
                } else { _sdrFreq = ''; }
            }).observe(row, { attributes: true, attributeFilter: ['class'] });
        }

        /* Watch AllStar — trigger on as-rx class being set, then read node info */
        var _asKey = '';
        function watchAsState() {
            var row = document.getElementById('asSidebarSection');
            if (!row) return;
            new MutationObserver(function() {
                var active = row.classList.contains('as-rx');
                if (active) {
                    var node = (document.getElementById('asDirectLinkNode') || {}).textContent.trim() ||
                               (document.getElementById('asNodeBadge')      || {}).textContent.trim();
                    var key = node || 'rx';
                    if (key !== _asKey) {
                        _asKey = key;
                        if (srcEnabled('as')) {
                            addEntry('as', node ? 'Node ' + node : 'RX');
                        }
                    }
                } else { _asKey = ''; }
            }).observe(row, { attributes: true, attributeFilter: ['class'] });
        }

        /* Watch YSF — trigger on rx-active class, read callsign + reflector */
        var _ysfSrc = '';
        function watchYsfRef() {
            var row = document.getElementById('ysfSection');
            if (!row) return;
            new MutationObserver(function() {
                var active = row.classList.contains('rx-active');
                if (active) {
                    var src = (document.getElementById('ysfSourceBadge')   || {}).textContent.trim();
                    var ref = (document.getElementById('ysfReflectorBadge') || {}).textContent.trim();
                    var key = src || ref;
                    if (key && key !== _ysfSrc) {
                        _ysfSrc = key;
                        if (srcEnabled('ysf')) {
                            addEntry('ysf', (src || '—') + (ref ? ' · ' + ref : ''));
                        }
                    }
                } else { _ysfSrc = ''; }
            }).observe(row, { attributes: true, attributeFilter: ['class'] });
        }

        /* Footer status strip */
        function sfSet(id, stId, cls, state) {
            var el = document.getElementById(id);
            var st = document.getElementById(stId);
            if (el) el.className = 'sf-item ' + cls;
            if (st) st.textContent = state;
        }

        function updateFooter() {
            /* DMR */
            var dmrRow = document.getElementById('dmrSection');
            if (dmrRow) {
                var rx = dmrRow.classList.contains('rx-active');
                var on = dmrRow.classList.contains('audio-on');
                var tg  = (document.getElementById('tgValue')     || {}).textContent.trim();
                var tgn = (document.getElementById('tgValueName') || {}).textContent.trim();
                var dmrLabel = rx ? (tgn || (tg ? 'TG ' + tg : 'Active')) : on ? 'Standby' : 'Muted';
                sfSet('sf-dmr', 'sf-dmr-state', rx ? 'sf-active' : on ? 'sf-idle' : '', dmrLabel);
            }
            /* AS */
            var asRow = document.getElementById('asSidebarSection');
            if (asRow) {
                var rx = asRow.classList.contains('as-rx');
                var on = asRow.classList.contains('audio-on');
                var stateTxt = (document.getElementById('asStateBadge')    || {}).textContent.trim();
                var node     = (document.getElementById('asDirectLinkNode') || {}).textContent.trim() ||
                               (document.getElementById('asNodeBadge')      || {}).textContent.trim();
                var asLabel = rx ? (node || 'Active') : node ? node : stateTxt || (on ? 'Standby' : 'Muted');
                sfSet('sf-as', 'sf-as-state', rx ? 'sf-active' : (node || on || stateTxt) ? 'sf-idle' : '', asLabel);
            }
            /* Trunk */
            var trRow = document.getElementById('trSection');
            if (trRow) {
                var rx = trRow.classList.contains('tr-active');
                var on = trRow.classList.contains('audio-on');
                var pausedEl = document.getElementById('trPausedBadge');
                var isPaused = pausedEl && pausedEl.style.display !== 'none';
                sfSet('sf-tr', 'sf-tr-state', rx ? 'sf-active' : on ? 'sf-scan' : '', rx ? 'Active' : isPaused ? 'Paused' : on ? 'Scanning' : 'Muted');
            }
            /* SDR */
            var sdrRow = document.getElementById('sdrSection');
            if (sdrRow) {
                var rx = sdrRow.classList.contains('rx-active');
                var on = sdrRow.classList.contains('audio-on');
                var offEl = document.getElementById('sdrOfflineBadge');
                var isOff = offEl && offEl.style.display !== 'none';
                var freq  = (document.getElementById('sdrFreqBadge') || {}).textContent || '';
                var held  = typeof _sdrHoldFreq !== 'undefined' && _sdrHoldFreq;
                var heldLabel = held ? ((typeof _sdrLastChannelData !== 'undefined' && (_sdrLastChannelData.channels[held] || {}).label) || held) : '';
                var sdrCls = isOff ? 'sf-err' : rx ? 'sf-active' : (held || on) ? 'sf-scan' : '';
                var sdrTxt = isOff ? 'Offline' : rx ? (freq || 'Active') : held ? ('🔒 ' + heldLabel) : on ? 'Scanning' : 'Muted';
                sfSet('sf-sdr', 'sf-sdr-state', sdrCls, sdrTxt);
            }
            /* YSF */
            var ysfRow = document.getElementById('ysfSection');
            if (ysfRow) {
                var rx = ysfRow.classList.contains('rx-active');
                var on = ysfRow.classList.contains('audio-on');
                var offEl = document.getElementById('ysfOfflineBadge');
                var isOff = offEl && offEl.style.display !== 'none';
                var ref   = (document.getElementById('ysfReflectorBadge') || {}).textContent.trim();
                var ysfLabel = isOff ? 'Offline' : rx ? (ref || 'Active') : on ? (ref || 'Idle') : 'Muted';
                sfSet('sf-ysf', 'sf-ysf-state', isOff ? 'sf-err' : rx ? 'sf-active' : on ? 'sf-idle' : '', ysfLabel);
            }
        }
        setInterval(updateFooter, 2000);

        document.addEventListener('DOMContentLoaded', function() {
            _logEl = document.getElementById('actLogEntries');
            watchDmrTx();
            watchTrTg();
            watchSdrFreq();
            watchAsState();
            watchYsfRef();
            updateClock();
            updateFooter();
        });
    })();
    </script>
</body>
</html>
'''

@app.route('/')
def index():
    return render_template_string(HTML, audio_ws_url=AUDIO_WS_URL,
                                  dvswitchplayer_port=DVSWITCHPLAYER_PORT,
                                  api_key=API_KEY)

@app.route('/api/stream')
def stream():
    def event_stream():
        q = queue.Queue()
        with sse_lock:
            sse_clients.append(q)
        try:
            yield f"data: {json.dumps({'event': 'tx_start' if active_tx['active'] else 'tx_end', **active_tx})}\n\n"
            while True:
                try:
                    data = q.get(timeout=30)
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with sse_lock:
                sse_clients.remove(q)
    return Response(event_stream(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

@app.route('/api/status')
def status():
    s = get_status()
    s['time'] = datetime.now().strftime("%H:%M:%S")
    return jsonify(s)

@app.route('/api/lastheard')
def last_heard():
    return jsonify(get_last_heard())

@app.route('/api/log/<log_key>')
def get_log(log_key):
    if log_key not in LOG_FILES:
        return jsonify({"error": "Unknown log"}), 404
    lines = min(int(request.args.get('lines', 50)), 500)
    path  = get_log_path(log_key)
    if not os.path.exists(path):
        return jsonify({"path": path, "lines": [f"Log file not found: {path}"]})
    try:
        result = subprocess.run(['tail', '-n', str(lines), path], capture_output=True, timeout=5)
        text   = result.stdout.decode('utf-8', errors='replace')
        return jsonify({"path": path, "lines": text.splitlines()})
    except Exception as e:
        return jsonify({"path": path, "lines": [f"Error reading log: {e}"]})

@app.route('/api/tgif', methods=['POST'])
def tgif():
    subprocess.Popen(
        ['/bin/bash', CONNECT_TGIF_SCRIPT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    last_state["network"] = "TGIF"
    save_last_state()
    return jsonify({"ok": True, "message": "Switching to TGIF (allow 20 seconds)..."})

@app.route('/api/bm', methods=['POST'])
def bm():
    subprocess.Popen(
        ['/bin/bash', CONNECT_BM_SCRIPT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    last_state["network"] = "BM"
    save_last_state()
    return jsonify({"ok": True, "message": "Switching to BrandMeister (allow 20 seconds)..."})

@app.route('/api/restart', methods=['POST'])
def restart():
    err = require_key()
    if err:
        return err
    run(f"sudo systemctl restart {STFU_SERVICE}")
    return jsonify({"ok": True, "message": "STFU service restarted"})

@app.route('/api/restart_ab', methods=['POST'])
def restart_ab():
    err = require_key()
    if err:
        return err
    run(f"sudo systemctl restart {ANALOG_BRIDGE_SERVICE}")
    def reregister():
        time.sleep(5)
        try:
            send_registration()
        except Exception as e:
            print(f"Re-registration error: {e}")
    threading.Thread(target=reregister, daemon=True).start()
    return jsonify({"ok": True, "message": "Analog Bridge restarted"})

@app.route('/api/restart_mmdvm', methods=['POST'])
def restart_mmdvm():
    err = require_key()
    if err:
        return err
    run(f"sudo systemctl restart {MMDVM_SERVICE}")
    return jsonify({"ok": True, "message": "MMDVM Bridge restarted"})

@app.route('/api/tune', methods=['POST'])
def tune():
    data = request.get_json()
    tg   = data.get('tg', '').strip()
    if not tg:
        return jsonify({"ok": False, "message": "No talkgroup provided"})
    if not tg.isdigit():
        return jsonify({"ok": False, "message": "Invalid talkgroup"})

    mode    = get_active_mode()
    network = "BM" if mode == "BrandMeister" else "TGIF"
    tg_name = lookup_tg(tg)
    now     = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    entry   = {"tg": tg, "name": tg_name, "network": network,
               "time": datetime.now().strftime("%H:%M:%S")}
    tune_history[:] = [h for h in tune_history if not (h['tg'] == tg and h['network'] == network)]
    tune_history.insert(0, entry)
    if len(tune_history) > HISTORY_MAX:
        tune_history.pop()

    last_state.update({"tg": tg, "tg_name": tg_name, "network": network, "time": now})
    save_last_state()

    out = run(f"ABINFO={ABINFO_ACTIVE} {DVSWITCH_SCRIPT} tune {tg}")
    msg = f"Tuned to TG {tg}" + (f" · {tg_name}" if tg_name else "") + f" ({network})"
    if out:
        msg += f" — [{out[:120]}]"
    return jsonify({"ok": True, "message": msg})

@app.route('/api/favorites', methods=['GET'])
def get_favs():
    with favorites_lock:
        return jsonify(favorites)

@app.route('/api/favorites', methods=['POST'])
def add_fav():
    data    = request.get_json()
    tg      = data.get('tg', '').strip()
    network = data.get('network', '').strip().upper()
    if not tg or not tg.isdigit():
        return jsonify({"ok": False, "message": "Invalid talkgroup"})
    if network not in ('BM', 'TGIF'):
        return jsonify({"ok": False, "message": "Invalid network"})
    cache = tg_cache_bm if network == 'BM' else tg_cache_tgif
    name  = cache.get(tg, '')
    with favorites_lock:
        fav = favorites.setdefault(network, [])
        if any(f['tg'] == tg for f in fav):
            return jsonify({"ok": True, "message": f"TG {tg} already in {network} favorites"})
        fav.append({"tg": tg, "name": name})
        save_favorites(favorites)
    return jsonify({"ok": True, "message": f"Saved TG {tg} to {network} favorites"})

@app.route('/api/favorites/<network>/<tg>', methods=['DELETE'])
def remove_fav(network, tg):
    network = network.upper()
    if network not in ('BM', 'TGIF'):
        return jsonify({"ok": False, "message": "Invalid network"})
    with favorites_lock:
        favorites[network] = [f for f in favorites.get(network, []) if f['tg'] != tg]
        save_favorites(favorites)
    return jsonify({"ok": True, "message": f"Removed TG {tg} from {network} favorites"})

@app.route('/api/as_favorites', methods=['GET'])
def get_as_favs():
    with as_favorites_lock:
        return jsonify(as_favorites)

@app.route('/api/as_favorites', methods=['POST'])
def add_as_fav():
    data  = request.get_json()
    node  = str(data.get('node', '')).strip()
    label = data.get('label', '').strip()
    if not node.isdigit():
        return jsonify({"ok": False, "message": "Invalid node number"})
    with as_favorites_lock:
        if any(f['node'] == node for f in as_favorites):
            return jsonify({"ok": True, "message": f"Node {node} already in favorites"})
        as_favorites.append({"node": node, "label": label})
        save_as_favorites(as_favorites)
    return jsonify({"ok": True, "message": f"Saved node {node} to favorites"})

@app.route('/api/as_favorites/<node>', methods=['DELETE'])
def remove_as_fav(node):
    with as_favorites_lock:
        before = len(as_favorites)
        as_favorites[:] = [f for f in as_favorites if f['node'] != node]
        save_as_favorites(as_favorites)
    return jsonify({"ok": True, "message": f"Removed node {node} from favorites"})

@app.route('/api/tune_history', methods=['GET'])
def get_tune_history():
    return jsonify(tune_history)

@app.route('/api/stats/bw')
def get_bw_stats():
    return jsonify(_bw_rates)

_PTT_WORKLET_JS = """\
class MicDecimator extends AudioWorkletProcessor {
    constructor(options) {
        super();
        this._ratio  = options.processorOptions.ratio;
        this._acc    = 0.0;
        this._accN   = 0;
        this._outBuf = new Float32Array(160);
        this._outPos = 0;
        this._active = false;  // only send frames while PTT is held
        this.port.onmessage = (e) => {
            if (e.data === 'start') {
                // Flush any accumulated partial buffer so the first
                // frame sent is clean audio from this press only.
                this._acc    = 0.0;
                this._accN   = 0;
                this._outPos = 0;
                this._active = true;
            } else if (e.data === 'stop') {
                this._active = false;
            }
        };
    }
    process(inputs) {
        const ch = inputs[0] && inputs[0][0];
        if (!ch || !this._active) return true;
        for (let i = 0; i < ch.length; i++) {
            this._acc += ch[i];
            this._accN++;
            if (this._accN === this._ratio) {
                const s = this._acc / this._ratio;
                this._outBuf[this._outPos++] = s;
                this._acc  = 0.0;
                this._accN = 0;
                if (this._outPos === 160) {
                    const out = new Int16Array(160);
                    for (let k = 0; k < 160; k++)
                        out[k] = Math.max(-32768, Math.min(32767, this._outBuf[k] * 32767 | 0));
                    this.port.postMessage(out.buffer, [out.buffer]);
                    this._outPos = 0;
                }
            }
        }
        return true;
    }
}
registerProcessor('mic-decimator', MicDecimator);
"""

@app.route('/api/ptt-worklet.js')
def ptt_worklet_js():
    from flask import Response as _R
    return _R(_PTT_WORKLET_JS, mimetype='application/javascript')


@app.route('/api/debug/abinfo')
def debug_abinfo():
    try:
        with open(ABINFO_ACTIVE) as f:
            raw = json.load(f)
        return jsonify({"ok": True, "path": ABINFO_ACTIVE, "data": raw})
    except Exception as e:
        return jsonify({"ok": False, "path": ABINFO_ACTIVE, "error": str(e)})

# -------------------------
# ALLSTAR ROUTES
# -------------------------
@app.route('/api/allstar/status')
def allstar_status():
    return jsonify(allstar_mgr.status)


@app.route('/api/allstar/nodes')
def allstar_nodes():
    return jsonify({'nodes': allstar_mgr.linked_nodes})


@app.route('/api/allstar/debug')
def allstar_debug():
    c = allstar_mgr.client
    if not c:
        return jsonify({'client': None})
    return jsonify({
        'state':      c.state,
        'error':      c.error_msg,
        'node':       c.node,
        'host':       c.host,
        'port':       c.port,
        'username':   c.username,
        'context':    c.context,
        'running':    c._running,
        'src_call':   c._src_call,
        'dst_call':   c._dst_call,
        'oseqno':     c._oseqno,
        'iseqno':     c._iseqno,
        'call_token':  c._call_token is not None,
        'local_port':  c.local_port,
        'local_addr':  c._sock.getsockname() if c._sock else None,
        'last_rx':       c.last_rx,
        'rx_frames':     c.rx_frames,
        'error':         c.error_msg,
        'text_frames':   allstar_mgr._last_text_frames,
        'linked_nodes':  allstar_mgr.linked_nodes,
        'ami_configured': bool(ALLSTAR_AMI_SECRET),
    })


@app.route('/api/debug/ami')
def debug_ami():
    """Run an immediate AMI query and return raw result — for testing AMI setup."""
    node = allstar_mgr.client.node if allstar_mgr.client else ALLSTAR_NODE
    result = allstar_mgr._ami_query_nodes(str(node))
    # Also run a discovery query so we can see the actual rpt CLI commands available
    raw_nodes = allstar_mgr._ami_raw_cmd(f'rpt nodes {node}')
    raw_lstats = allstar_mgr._ami_raw_cmd(f'rpt lstats {node}')
    return jsonify({
        'node': node,
        'ami_host': ALLSTAR_HOST,
        'ami_port': ALLSTAR_AMI_PORT,
        'ami_user': ALLSTAR_AMI_USER,
        'ami_configured': bool(ALLSTAR_AMI_SECRET),
        'result': result,
        'error': allstar_mgr._ami_last_error,
        'rpt_nodes_raw': raw_nodes,
        'rpt_lstats_raw': raw_lstats,
    })


@app.route('/api/allstar/connect', methods=['POST'])
def allstar_connect():
    data    = request.get_json() or {}
    node    = str(data.get('node', '')).strip() or ALLSTAR_NODE
    ok, msg = allstar_mgr.connect(node)
    return jsonify({'ok': ok, 'message': msg})


@app.route('/api/allstar/disconnect', methods=['POST'])
def allstar_disconnect():
    allstar_mgr.disconnect()  # also clears direct_links
    return jsonify({'ok': True, 'message': 'Disconnected from Allstar'})


@app.route('/api/allstar/link', methods=['POST'])
def allstar_link():
    data   = request.get_json() or {}
    remote = str(data.get('node', '')).strip()
    mode   = data.get('mode', 'monitor')
    if not remote.isdigit():
        return jsonify({'ok': False, 'message': 'Invalid node number'})
    if not allstar_mgr.client or allstar_mgr.client.state != 'connected':
        return jsonify({'ok': False, 'message': 'Not connected to Allstar'})
    prefix = '*2' if mode == 'monitor' else '*3'
    try:
        allstar_mgr.send_dtmf(prefix + remote)
        allstar_mgr.add_direct_link(remote)
        return jsonify({'ok': True, 'message': f'Linking to {remote} ({mode})...'})
    except RuntimeError as e:
        return jsonify({'ok': False, 'message': str(e)})


@app.route('/api/allstar/unlink', methods=['POST'])
def allstar_unlink():
    data   = request.get_json() or {}
    remote = str(data.get('node', '')).strip()
    if not remote.isdigit():
        return jsonify({'ok': False, 'message': 'Invalid node number'})
    if not allstar_mgr.client or allstar_mgr.client.state != 'connected':
        return jsonify({'ok': False, 'message': 'Not connected to Allstar'})
    try:
        allstar_mgr.send_dtmf('*1' + remote)
        allstar_mgr.remove_direct_link(remote)
        return jsonify({'ok': True, 'message': f'Unlinking {remote}...'})
    except RuntimeError as e:
        return jsonify({'ok': False, 'message': str(e)})


@app.route('/api/allstar/command', methods=['POST'])
def allstar_command():
    data = request.get_json() or {}
    cmd  = str(data.get('cmd', '')).strip()
    if not cmd:
        return jsonify({'ok': False, 'message': 'No command'})
    if not allstar_mgr.client or allstar_mgr.client.state != 'connected':
        return jsonify({'ok': False, 'message': 'Not connected to Allstar'})
    try:
        allstar_mgr.send_dtmf(cmd)
        return jsonify({'ok': True, 'message': f'Sent: {cmd}'})
    except RuntimeError as e:
        return jsonify({'ok': False, 'message': str(e)})


@sock.route('/ws/ysf-audio')
def ysf_audio_ws(ws):
    q = queue.Queue(maxsize=100)
    ysf_audio_relay.add_listener(q)
    try:
        while True:
            try:
                pcm = q.get(timeout=5)
            except queue.Empty:
                continue
            ws.send(pcm)
    except Exception:
        pass
    finally:
        ysf_audio_relay.remove_listener(q)


@sock.route('/ws/allstar-audio')
def allstar_audio_ws(ws):
    q = queue.Queue(maxsize=100)
    allstar_mgr.add_listener(q)
    try:
        while True:
            try:
                pcm = q.get(timeout=5)
            except queue.Empty:
                continue
            ws.send(pcm)
    except Exception:
        pass
    finally:
        allstar_mgr.remove_listener(q)


# -------------------------
# TRUNK RECORDER ENDPOINTS
# -------------------------

@app.route('/api/call-upload', methods=['POST'])
def tr_call_upload():
    """Compatible with Trunk Recorder's rdio-scanner uploader plugin."""
    key = request.form.get('key', '')
    valid_keys = set(TR_API_KEY) if isinstance(TR_API_KEY, list) else ({TR_API_KEY} if TR_API_KEY else set())
    if valid_keys and key not in valid_keys:
        return jsonify({'error': 'unauthorized'}), 401

    f = request.form

    # SDRTrunk sends a startup probe with {'system': '2', 'test': '1'} — ignore it
    if f.get('test'):
        return 'Incomplete call data: no talkgroup\n', 200

    # TR sends systemLabel; SDRTrunk sends system — accept both
    short_name = f.get('systemLabel') or f.get('system') or 'unknown'
    tg_id_raw  = f.get('talkgroup', '0')
    try:
        tg_id = int(tg_id_raw)
    except ValueError:
        tg_id = 0

    ts_raw = f.get('dateTime', '')
    try:
        start_time = int(ts_raw)
    except ValueError:
        start_time = int(time.time())

    try:
        freq = int(f.get('frequency', 0))
    except ValueError:
        freq = 0

    try:
        src_list = json.loads(f.get('sources', '[]'))
    except Exception:
        src_list = []
    # SDRTrunk sends a single 'source' string instead of a 'sources' JSON array
    if not src_list and f.get('source'):
        try:
            src_list = [{'src': int(f.get('source'))}]
        except (ValueError, TypeError):
            pass

    # Register system label on first appearance
    if short_name not in tr_systems:
        tr_systems[short_name] = TR_SYSTEMS.get(short_name, short_name)

    # Enrich talkgroup fields from imported RR data if TR didn't supply them
    with tr_talkgroups_lock:
        tg_lookup = tr_talkgroups.get(short_name, {}).get(tg_id, {})
    tg_tag   = f.get('talkgroupTag', '')   or tg_lookup.get('tag', '')
    tg_group = f.get('talkgroupGroup', '') or tg_lookup.get('group', '')
    tg_desc  = f.get('talkgroupName', '')  or tg_lookup.get('description', '')
    tg_label = f.get('talkgroupLabel', '')

    # Sum error count across all frequency slots
    try:
        freq_list = json.loads(f.get('frequencies', '[]'))
        error_count = sum(int(fq.get('errorCount', 0)) for fq in freq_list)
    except Exception:
        error_count = 0

    # Save audio file
    audio_filename = None
    audio_file = request.files.get('audio')
    if audio_file and audio_file.filename:
        ext = os.path.splitext(audio_file.filename)[1] or '.m4a'
        audio_filename = f"{short_name}_{tg_id}_{start_time}_{uuid.uuid4().hex[:6]}{ext}"
        audio_file.save(os.path.join(TR_AUDIO_DIR, audio_filename))

    call = {
        'id':                    uuid.uuid4().hex[:8],
        'system':                short_name,
        'system_label':          tr_systems.get(short_name, short_name),
        'talkgroup':             tg_id,
        'talkgroup_tag':         tg_tag,
        'talkgroup_label':       tg_label,
        'talkgroup_group':       tg_group,
        'talkgroup_description': tg_desc,
        'start_time':            start_time,
        'call_length':           0,
        'emergency':             False,
        'encrypted':             False,
        'freq':                  freq,
        'error_count':           error_count,
        'srcList':               src_list,
        'audio':                 audio_filename,
        'received':              time.time(),
    }

    # Track seen talkgroups for the TG console
    with tr_talkgroups_lock:
        tr_seen_tgs.setdefault(short_name, {})[tg_id] = {
            'tag':         tg_tag,
            'label':       tg_label,
            'group':       tg_group,
            'description': tg_desc,
        }

    evicted_audio = None
    with tr_calls_lock:
        new_ts = call.get('start_time', 0)
        i = 0
        while i < len(tr_calls) and tr_calls[i].get('start_time', 0) > new_ts:
            i += 1
        tr_calls.insert(i, call)
        if len(tr_calls) > TR_MAX_CALLS:
            old = tr_calls.pop()
            evicted_audio = old.get('audio')
        _save_tr_calls()

    if evicted_audio:
        try:
            os.remove(os.path.join(TR_AUDIO_DIR, evicted_audio))
        except OSError:
            pass

    push_event({'event': 'tr_call', **call})
    return 'Call imported successfully.\n', 200


@app.route('/api/tr/calls')
def tr_calls_list():
    with tr_calls_lock:
        return jsonify(list(tr_calls))


@app.route('/api/tr/systems')
def tr_systems_list():
    return jsonify([{'short_name': k, 'label': v} for k, v in tr_systems.items()])


@app.route('/api/tr/audio/<path:filename>')
def tr_audio(filename):
    filename = os.path.basename(filename)  # strip any path traversal
    path = os.path.join(TR_AUDIO_DIR, filename)
    if not os.path.isfile(path):
        return '', 404
    return send_file(path)


@app.route('/api/tr/talkgroups/<short_name>', methods=['POST'])
def tr_tg_import(short_name):
    """Accept a RadioReference CSV upload and store talkgroup data for a system."""
    f = request.files.get('file')
    if not f:
        return jsonify({'ok': False, 'message': 'No file provided'}), 400

    import csv, io
    text   = f.read().decode('utf-8-sig', errors='replace')
    reader = csv.DictReader(io.StringIO(text))

    # Normalise header names — RadioReference uses "Alpha Tag", "Description", "Tag", "Group", "Dec"/"Decimal"
    tg_data = {}
    rows    = 0

    # Column name aliases (case-insensitive) to handle minor RR format variations
    def _col(row, *names):
        for n in names:
            for k, v in row.items():
                if k and k.strip().lower() == n.lower():
                    return v.strip() if v else ''
        return ''

    for row in reader:
        dec = _col(row, 'Decimal', 'Dec', 'DEC')
        if not dec:
            continue
        try:
            tg_id = int(dec)
        except ValueError:
            continue
        tg_data[tg_id] = {
            'label':       _col(row, 'Alpha Tag', 'Alpha', 'Label'),
            'description': _col(row, 'Description', 'Desc'),
            'group':       _col(row, 'Group'),
            'tag':         _col(row, 'Tag'),   # category (Fire, Law, EMS, etc.)
        }
        rows += 1

    if not rows:
        return jsonify({'ok': False, 'message': 'No valid talkgroup rows found — check CSV format (expected columns: Decimal, Alpha Tag, Description, Tag, Group)'})

    with tr_talkgroups_lock:
        tr_talkgroups[short_name] = tg_data

    # Persist to disk
    try:
        with open(_tg_file(short_name), 'w') as out:
            json.dump({str(k): v for k, v in tg_data.items()}, out, indent=2)
    except Exception as e:
        return jsonify({'ok': True, 'message': f'Loaded {rows} talkgroups (disk save failed: {e})', 'count': rows})

    # Register system label if not already known
    if short_name not in tr_systems:
        tr_systems[short_name] = TR_SYSTEMS.get(short_name, short_name)

    return jsonify({'ok': True, 'message': f'Imported {rows} talkgroups for {short_name}', 'count': rows})


@app.route('/api/tr/talkgroups/<short_name>', methods=['GET'])
def tr_tg_get(short_name):
    """Return full talkgroup dict for a system (imported + seen from calls)."""
    with tr_talkgroups_lock:
        imported = tr_talkgroups.get(short_name, {})
        seen     = tr_seen_tgs.get(short_name, {})
    merged = {**imported}
    for tg_id, info in seen.items():
        if tg_id not in merged:
            merged[tg_id] = info
    return jsonify([{'id': k, **v} for k, v in sorted(merged.items())])


@app.route('/api/tr/talkgroups')
def tr_tg_summary():
    """Return count of loaded talkgroups per system."""
    with tr_talkgroups_lock:
        return jsonify([{'short_name': k, 'label': tr_systems.get(k, k), 'count': len(v)}
                        for k, v in tr_talkgroups.items()])


@sock.route('/ws/allstar-tx')
def allstar_tx_ws(ws):
    """Persistent TX WebSocket — one connection per Allstar session, reused across PTT presses.

    Protocol (text messages from browser):
      'start' — key TX (send RADIO_KEY or DTMF *99), begin accepting audio frames
      'stop'  — unkey TX; connection stays open for the next press
      anything else — ignored (keepalive ping)

    Binary messages (Int16 PCM, 320 bytes = 20 ms of 8 kHz audio):
      Forwarded to IAX2 as ulaw voice frames only while keyed.

    Keeping a persistent connection avoids a fresh TLS/HTTP handshake on every
    PTT press, which fixes a Chrome HTTP/2 WebSocket upgrade failure where Chrome
    tries RFC 8441 extended CONNECT on the existing h2 session and gets an error
    the browser surfaces as "Invalid frame header".
    """
    import time as _time, struct as _struct
    ptt_mode = 'DTMF' if ALLSTAR_DTMF_PTT else 'RADIO_KEY'
    keyed = False
    frames_sent = peak_sample = 0
    _last_send = 0.0

    try:
        while True:
            data = ws.receive()
            if data is None:
                break  # client disconnected

            if isinstance(data, str):
                cmd = data.strip()

                if cmd == 'start' and not keyed:
                    allstar_mgr.reset_voice_ts()
                    keyed = True
                    frames_sent = peak_sample = 0
                    _last_send = 0.0
                    try:
                        if ALLSTAR_DTMF_PTT:
                            allstar_mgr.send_dtmf('*99')
                            app.logger.warning('Allstar TX: DTMF *99 sent (phone-patch key)')
                            _time.sleep(0.6)
                        else:
                            allstar_mgr.send_radio_key(True)
                            app.logger.warning('Allstar TX: RADIO_KEY sent')
                    except Exception as e:
                        app.logger.warning(f'Allstar TX ({ptt_mode}): key failed: {e}')

                elif cmd == 'stop' and keyed:
                    keyed = False
                    app.logger.warning(
                        f'Allstar TX ({ptt_mode}): done — {frames_sent} PCM chunks, '
                        f'peak={peak_sample} (0=silence, 32767=max)'
                    )
                    try:
                        if ALLSTAR_DTMF_PTT:
                            allstar_mgr.send_dtmf('#')
                            app.logger.warning('Allstar TX: DTMF # sent (phone-patch unkey)')
                        else:
                            allstar_mgr.send_radio_key(False)
                            app.logger.warning('Allstar TX: RADIO_UNKEY sent')
                    except Exception as e:
                        app.logger.warning(f'Allstar TX ({ptt_mode}): unkey failed: {e}')
                # else: keepalive ping or unknown — ignore

            elif isinstance(data, bytes) and len(data) >= 2 and keyed:
                n = len(data) // 2
                for s in _struct.unpack_from(f'<{n}h', data):
                    if abs(s) > peak_sample:
                        peak_sample = abs(s)
                # Pace IAX2 sends to ~20ms intervals to prevent burst delivery.
                now = _time.monotonic()
                gap = now - _last_send
                if _last_send and gap < 0.018:
                    _time.sleep(0.018 - gap)
                allstar_mgr.send_voice(data)
                _last_send = _time.monotonic()
                frames_sent += 1

    except Exception as e:
        app.logger.warning(f'Allstar TX: stream error: {e}')
    finally:
        if keyed:
            app.logger.warning('Allstar TX: cleanup unkey on disconnect')
            try:
                if ALLSTAR_DTMF_PTT:
                    allstar_mgr.send_dtmf('#')
                else:
                    allstar_mgr.send_radio_key(False)
            except Exception:
                pass


# -------------------------
# SDR SCANNER PROXY ENDPOINTS
# -------------------------

@app.route('/api/sdr/state')
def sdr_state():
    return jsonify(_sdr_state_snapshot())

@app.route('/api/sdr/skip', methods=['POST'])
def sdr_skip():
    data = request.get_json(silent=True) or {}
    payload = json.dumps(data).encode() if data else b''
    headers = {'Content-Type': 'application/json'} if data else {}
    try:
        r = urllib.request.urlopen(
            urllib.request.Request(_sdr_api_url('/api/skip'), method='POST',
                                   data=payload, headers=headers),
            timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/resume', methods=['POST'])
def sdr_resume():
    try:
        r = urllib.request.urlopen(
            urllib.request.Request(_sdr_api_url('/api/resume'), method='POST', data=b''),
            timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/hold', methods=['POST'])
def sdr_hold():
    data = request.get_json() or {}
    payload = json.dumps(data).encode()
    try:
        req = urllib.request.Request(
            _sdr_api_url('/api/hold'), method='POST', data=payload,
            headers={'Content-Type': 'application/json'})
        r = urllib.request.urlopen(req, timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/channel', methods=['PUT'])
def sdr_channel_put():
    data = request.get_json() or {}
    payload = json.dumps(data).encode()
    try:
        req = urllib.request.Request(
            _sdr_api_url('/api/channel'), method='PUT', data=payload,
            headers={'Content-Type': 'application/json'})
        r = urllib.request.urlopen(req, timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/channel/<freq>', methods=['DELETE'])
def sdr_channel_delete(freq):
    try:
        req = urllib.request.Request(
            _sdr_api_url(f'/api/channel/{freq}'), method='DELETE', data=b'')
        r = urllib.request.urlopen(req, timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/bank', methods=['POST'])
def sdr_bank():
    data = request.get_json() or {}
    payload = json.dumps(data).encode()
    try:
        req = urllib.request.Request(
            _sdr_api_url('/api/bank'), method='POST', data=payload,
            headers={'Content-Type': 'application/json'})
        r = urllib.request.urlopen(req, timeout=3)
        return jsonify({'ok': True}), r.status
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

@app.route('/api/sdr/stream')
def sdr_stream():
    """Proxy the scanner's HTTP WAV audio stream to the browser."""
    global _sdr_proxy_samples
    with _sdr_proxy_lock:
        _sdr_proxy_samples = 0   # reset per-connection so browser currentTime=0 aligns
    url = _sdr_api_url('/stream')
    try:
        req = urllib.request.Request(url)
        r = urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        return jsonify({'error': str(e)}), 502
    content_type = r.headers.get('Content-Type', 'audio/wav')
    def generate():
        global _sdr_proxy_samples
        try:
            while True:
                chunk = r.read(4096)
                if not chunk:
                    break
                with _sdr_proxy_lock:
                    _sdr_proxy_samples += len(chunk) // 2  # 16-bit mono PCM samples
                yield chunk
        finally:
            try: r.close()
            except Exception: pass
    return Response(generate(), content_type=content_type,
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


# -------------------------
# YSF DECODER PROXY ENDPOINTS
# -------------------------

def _ysf_api_url(path):
    return YSF_DECODER_URL.rstrip('/') + path

def _ysf_ws_url():
    return YSF_DECODER_URL.rstrip('/').replace('http://', 'ws://').replace('https://', 'wss://') + '/ws'


@app.route('/api/ysf/status')
def ysf_status():
    """Proxy the YSF decoder /status, injecting current Startup= as reflector name."""
    try:
        r = urllib.request.urlopen(_ysf_api_url('/status'), timeout=3)
        d = json.loads(r.read())
    except Exception as e:
        return jsonify({'error': str(e), 'connected': False}), 502
    # If ysf_decoder doesn't know the reflector, read it from the gateway ini
    if not d.get('reflector'):
        startup = _ysf_read_ini_startup()
        if startup:
            # startup is the gateway internal name (e.g. "US-TEXAS SADRC");
            # find the matching cache entry to get the human name and designator
            ref = next(
                (r for r in (_ysf_reflector_cache or [])
                 if _ysf_gateway_name(r) == startup),
                None,
            )
            d['reflector']    = ref['name'] if ref else startup
            d['reflector_id'] = ref['id']   if ref else startup
    return jsonify(d)

@sock.route('/api/ysf/ws')
def ysf_ws_proxy(ws):
    """Relay ysf_decoder /ws events to browser WebSocket clients."""
    try:
        import websocket as _wsc
        conn = _wsc.create_connection(_ysf_ws_url(), timeout=35)
    except Exception as e:
        try:
            ws.send(json.dumps({"event": "error", "msg": str(e)}))
        except Exception:
            pass
        return
    try:
        while True:
            msg = conn.recv()
            ws.send(msg)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


@app.route('/api/ysf/stream')
def ysf_stream():
    """Proxy the YSF decoder live WAV stream to the browser."""
    url = _ysf_api_url('/stream')
    try:
        r = urllib.request.urlopen(urllib.request.Request(url), timeout=10)
    except Exception as e:
        return jsonify({'error': str(e)}), 502
    content_type = r.headers.get('Content-Type', 'audio/wav')
    def generate():
        try:
            while True:
                chunk = r.read(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            try: r.close()
            except Exception: pass
    return Response(generate(), content_type=content_type,
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

_ysf_reflector_cache = []
_ysf_reflector_cache_ts = 0.0
YSF_REGISTRY_URL = 'https://refcheck.radio/api/hostfile-gate/fetch/json/ysf/'
YSF_CACHE_TTL = 3600  # refresh once per hour

def _parse_ysf_reflector_payload(payload):
    """Parse a refcheck.radio JSON payload into our internal list format."""
    reflectors = payload if isinstance(payload, list) else payload.get('reflectors', [])
    out = []
    for entry in reflectors:
        if not isinstance(entry, dict):
            continue
        ref_id = str(entry.get('designator', '')).strip()
        if not ref_id:
            continue
        out.append({
            'id':      ref_id,
            'name':    str(entry.get('name', ref_id)).strip(),
            'desc':    str(entry.get('description', '') or '').strip(),
            'ip':      str(entry.get('ipv4', '') or '').strip(),
            'port':    int(entry.get('port', 42000) or 42000),
            'country': str(entry.get('country', '') or '').strip().upper(),
            'xx':      bool(entry.get('use_xx_prefix', False)),
        })
    return out

def _ysf_gateway_name(ref):
    """Build the internal name YSFGateway uses when matching Startup=.

    Gateway 20260323 constructs: country + "-" + uppercase(name).
    When use_xx_prefix is True it uses "XX" in place of the country code.
    """
    name = ref.get('name', '').upper()
    country = ref.get('country', '')
    if ref.get('xx'):
        prefix = 'XX'
    else:
        prefix = country
    return (prefix + '-' if prefix else '') + name


def _gateway_add_name_key(payload):
    """Return payload with "Name" (capital N) added to each reflector entry.

    YSFGateway 20260323 reads the "Name" key (capital N) from the JSON when
    matching the Startup= value. refcheck.radio returns lowercase "name", so
    we add the capital-N copy before writing the file to disk.
    """
    reflectors = payload if isinstance(payload, list) else payload.get('reflectors', [])
    upgraded = []
    for entry in reflectors:
        e = dict(entry)
        if 'Name' not in e:
            e['Name'] = e.get('name', '')
        upgraded.append(e)
    if isinstance(payload, list):
        return upgraded
    return dict(payload, reflectors=upgraded)


def _fetch_ysf_reflectors():
    """Return the YSF reflector list.

    Priority:
      1. In-memory cache (1-hour TTL)
      2. YSFHosts.json already on disk (gateway directory)
      3. refcheck.radio API (requires YSF_HOSTS_TOKEN, rate-limited)
    """
    global _ysf_reflector_cache, _ysf_reflector_cache_ts
    import time as _time
    now = _time.time()
    if _ysf_reflector_cache and (now - _ysf_reflector_cache_ts) < YSF_CACHE_TTL:
        return _ysf_reflector_cache, None

    hosts_path = os.path.join(os.path.dirname(os.path.abspath(YSF_GATEWAY_INI)), 'YSFHosts.json')

    # Try reading the file that's already on disk (static copy or previous API download)
    try:
        with open(hosts_path, 'r') as f:
            payload = json.load(f)
        out = _parse_ysf_reflector_payload(payload)
        if out:
            # Upgrade file in-place if it's missing the "Name" key the gateway needs
            reflectors = payload if isinstance(payload, list) else payload.get('reflectors', [])
            if reflectors and 'Name' not in reflectors[0]:
                payload = _gateway_add_name_key(payload)
                try:
                    with open(hosts_path, 'w') as f:
                        json.dump(payload, f)
                except Exception:
                    pass
            _ysf_reflector_cache = out
            _ysf_reflector_cache_ts = now
            return out, None
    except Exception:
        pass

    # File missing or unreadable — try the API
    if not YSF_HOSTS_TOKEN:
        return _ysf_reflector_cache or None, 'No hosts file on disk and no API token configured'
    try:
        headers = {'User-Agent': 'dispatcher/1.0',
                   'Authorization': f'Token {YSF_HOSTS_TOKEN}'}
        req = urllib.request.Request(YSF_REGISTRY_URL, headers=headers)
        r = urllib.request.urlopen(req, timeout=10)
        payload = json.loads(r.read().decode('utf-8', errors='replace'))
    except Exception as e:
        return _ysf_reflector_cache or None, str(e)

    out = _parse_ysf_reflector_payload(payload)
    if out:
        try:
            with open(hosts_path, 'w') as f:
                json.dump(_gateway_add_name_key(payload), f)
        except Exception:
            pass
        _ysf_reflector_cache = out
        _ysf_reflector_cache_ts = now
    return out or _ysf_reflector_cache, None

@app.route('/api/ysf/reflectors')
def ysf_reflectors():
    """Return YSF reflector list from pistar.uk (cached 1 hour)."""
    data, err = _fetch_ysf_reflectors()
    if not data:
        # Fall back to local hosts file
        try:
            with open(YSF_HOSTS_FILE, 'r', errors='replace') as f:
                lines = f.readlines()
            data = []
            for line in lines:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split(';')
                if len(parts) >= 4:
                    p = [x.strip() for x in parts]
                    data.append({
                        'id':   p[0],
                        'name': p[1] if len(p) > 1 else p[0],
                        'desc': p[2] if len(p) > 2 else '',
                        'ip':   p[3] if len(p) > 3 else '',
                        'port': int(p[4]) if len(p) > 4 and p[4].isdigit() else 42000,
                    })
        except Exception as e2:
            return jsonify({'error': f'Registry: {err}  Local: {e2}'}), 502
    return jsonify(data)

def _ysf_read_ini_startup():
    """Return the current Startup= value from YSFGateway.ini, or ''."""
    try:
        import re as _re
        with open(YSF_GATEWAY_INI, 'r') as f:
            ini = f.read()
        m = _re.search(r'^Startup\s*=\s*(.+)', ini, _re.MULTILINE)
        return m.group(1).strip() if m else ''
    except Exception:
        return ''

@app.route('/api/ysf/connect', methods=['POST'])
def ysf_connect():
    """Update Startup= in YSFGateway.ini and restart the gateway."""
    deny = require_key()
    if deny:
        return deny
    data = request.get_json(silent=True) or {}
    ref_id = str(data.get('name', '')).strip()
    if not ref_id:
        return jsonify({'ok': False, 'message': 'name required'}), 400

    label = str(data.get('label', '')).strip()

    # Build the internal name the gateway uses for Startup= matching:
    # country + "-" + uppercase(name)  (e.g. "US-TEXAS SADRC")
    ref_entry = next((r for r in (_ysf_reflector_cache or []) if r.get('id') == ref_id), None)
    if ref_entry:
        startup_name = _ysf_gateway_name(ref_entry)
    else:
        startup_name = label or ref_id

    import re as _re
    try:
        with open(YSF_GATEWAY_INI, 'r') as f:
            ini = f.read()
        # Update Startup=
        if _re.search(r'^Startup\s*=', ini, _re.MULTILINE):
            ini = _re.sub(r'^(Startup\s*=).*', f'Startup={startup_name}', ini, flags=_re.MULTILINE)
        else:
            ini += f'\nStartup={startup_name}\n'
        with open(YSF_GATEWAY_INI, 'w') as f:
            f.write(ini)
    except Exception as e:
        return jsonify({'ok': False, 'message': f'Failed to update ini: {e}'}), 500

    try:
        proc = subprocess.run(
            ['sudo', 'systemctl', 'restart', YSF_GATEWAY_SERVICE],
            capture_output=True, text=True, timeout=15
        )
        if proc.returncode != 0:
            msg = (proc.stdout + proc.stderr).strip() or 'systemctl restart failed'
            return jsonify({'ok': False, 'message': msg}), 500
    except subprocess.TimeoutExpired:
        return jsonify({'ok': False, 'message': 'Service restart timed out'}), 500
    except Exception as e:
        return jsonify({'ok': False, 'message': str(e)}), 500

    return jsonify({'ok': True, 'message': 'OK', 'id': startup_name, 'display': label or startup_name})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=LISTEN_PORT, debug=False, threaded=True)
