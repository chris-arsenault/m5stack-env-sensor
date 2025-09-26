################################################################################
# AtomS3U ENV-III — Microdot-based IoT firmware
#  - UDP discovery (JSON)
#  - HTTP API with Basic Auth via Microdot: "/", "/sensors", "/config"
#  - Persistent tags (NVS with file fallback)
#  - High-res timestamps, NTP sync + daily resync (jitter/backoff)
################################################################################
import json, time, gc, socket, select, network, _thread
from machine import I2C, Pin
from unit import ENVUnit
import M5
from M5 import *
from hardware import *
# ────────────────────────── compat / optional imports ─────────────────────────
try:    import uerrno as errno
except: import errno
try:    import ntptime          # NTP for wall clock seconds
except: ntptime = None
try:
    import esp32               # NVS persistence
    _nvs = esp32.NVS("app")
except Exception:
    _nvs = None
try:    import urandom as _rand # jitter
except: _rand = None
try:
    from md import Microdot, Response
except Exception:
    raise RuntimeError("Microdot not found. Copy microdot.py to the device (e.g., /lib/microdot.py).")
# ───────────────────────────── configuration ──────────────────────────────────
WIFI_SSID, WIFI_PASSWORD = "SSID", "PW"
AUTH_USERNAME, AUTH_PASSWORD = "UN", "PW"
HTTP_PORT, DISCOVERY_PORT = 80, 12343
DEVICE_TYPE, MODEL = "M5AtomS3U", "AtomS3U-ENV3"
DEVICE_ID = "ATOM3U-ENV3-002"          # set per device; leave "" to use MAC fallback
RESYNC_INTERVAL_MS = 24*60*60*1000     # ~24h
CHECK_INTERVAL_MS  = 60*1000           # check every 60s
MAX_JITTER_MS      = 5*60*1000         # up to 5 min jitter
CONFIG_PATH        = "/config.json"    # file fallback for tags
DEBUG = True
# ─────────────────────────── hardware / globals ───────────────────────────────
M5.begin()
rgb = RGB(io=35, n=1, type="WS2812")
i2c0 = I2C(0, scl=Pin(1), sda=Pin(2), freq=100000)
env_unit = ENVUnit(i2c=i2c0, type=3)
WLAN = network.WLAN(network.STA_IF)
wifi_connected = False
device_tags    = {}     # persisted KVP
# high-res timebase (NTP + monotonic)
_epoch_base_s  = None   # UTC secs when synced
_ticks_base_ms = None   # ticks_ms at that moment
# Microdot app
app = Microdot()
Response.default_content_type = 'application/json'
_latest = None        # dict with readings
_latest_ts = 0        # ticks_ms() when last updated
_sensor_err = None    # last error string (if any)
try:
    import _thread
    _i2c_lock = _thread.allocate_lock()
except Exception:
    _i2c_lock = None
# ───────────────────────────── utilities ──────────────────────────────────────
def log(*a):
    if DEBUG: print(*a)
def set_led(color):
    colors = {'red':0xff0000,'green':0x00ff00,'blue':0x0000ff,'yellow':0xffff00,
              'purple':0xff00ff,'cyan':0x00ffff,'white':0xffffff,'off':0}
    rgb.fill_color(colors.get(color,0))
if hasattr(time, "ticks_add"):
    ticks_add = time.ticks_add
else:
    def ticks_add(t, d): return (t + d) & 0x7fffffff
def _rand_jitter_ms():
    try:
        if _rand and hasattr(_rand, "getrandbits"):
            return int(_rand.getrandbits(16) % (MAX_JITTER_MS+1))
        return int(time.ticks_us() % (MAX_JITTER_MS+1))
    except Exception:
        return 0
def jresp(payload, status=200, extra_headers=None):
    body = json.dumps(payload)
    headers = {
        'Content-Type': 'application/json',
        'Access-Control-Allow-Origin': '*',
    }
    if extra_headers:
        headers.update(extra_headers)
    # Return tuple; Microdot will create the Response safely.
    return (body, status, headers)
# ─────────────────────────── persistence: tags ────────────────────────────────
def load_tags():
    # NVS first
    if _nvs:
        try:
            raw = _nvs.get_str("tags")
            if raw:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    device_tags.clear()
                    for k,v in obj.items():
                        device_tags[str(k)] = str(v)
                    print("Tags: loaded from NVS")
                    return
        except Exception:
            pass
    # file fallback
    try:
        with open(CONFIG_PATH,"r") as f:
            data = json.loads(f.read() or "{}")
        if isinstance(data, dict) and isinstance(data.get("tags"), dict):
            device_tags.clear()
            for k,v in data["tags"].items():
                device_tags[str(k)] = str(v)
            print("Tags: loaded from file")
            return
    except Exception:
        pass
    print("Tags: using defaults", device_tags)
def save_tags():
    if _nvs:
        try:
            _nvs.set_str("tags", json.dumps(device_tags))
            try: _nvs.commit()
            except Exception: pass
            log("Tags saved to NVS:", device_tags); return True
        except Exception:
            pass
    try:
        with open(CONFIG_PATH,"w") as f: f.write(json.dumps({"tags":device_tags}))
        log("Tags saved to file:", device_tags); return True
    except Exception:
        print("WARNING: failed to persist tags"); return False
def tags_set_many(d):
    changed=False
    for k,v in (d or {}).items():
        k=(str(k) if k is not None else "").strip()
        v=(str(v) if v is not None else "").strip()
        if not k: continue
        if len(k)>64: k=k[:64]
        if len(v)>256: v=v[:256]
        if device_tags.get(k)!=v:
            device_tags[k]=v; changed=True
    if changed: save_tags()
    return changed
def tags_delete(keys):
    changed=False
    for k in keys or []:
        k=(str(k) if k is not None else "").strip()
        if k in device_tags:
            device_tags.pop(k); changed=True
    if changed: save_tags()
    return changed
def tags_clear():
    device_tags.clear(); save_tags()
# ───────────────────────── timebase (NTP + monotonic) ─────────────────────────
def ntp_sync():
    global _epoch_base_s, _ticks_base_ms
    if ntptime is None:
        print("NTP unavailable; using monotonic timestamps.")
        return False
    try:
        ntptime.settime()
        _epoch_base_s  = int(time.time())
        _ticks_base_ms = time.ticks_ms()
        print("NTP synced @", _epoch_base_s)
        return True
    except Exception as e:
        print("NTP sync failed:", e)
        return False
def now_epoch_ms():
    if _epoch_base_s is not None and _ticks_base_ms is not None:
        return _epoch_base_s*1000 + int(time.ticks_diff(time.ticks_ms(), _ticks_base_ms))
    return int(time.ticks_ms())  # monotonic since boot
def now_iso8601_ms():
    ms = now_epoch_ms(); s, ms = ms//1000, ms%1000
    t = time.gmtime(s)
    return "%04d-%02d-%02dT%02d:%02d:%02d.%03dZ"%(t[0],t[1],t[2],t[3],t[4],t[5],ms)
def ntp_resync_loop():
    due = ticks_add(time.ticks_ms(), RESYNC_INTERVAL_MS + _rand_jitter_ms())
    while True:
        time.sleep_ms(CHECK_INTERVAL_MS)
        if not wifi_connected: continue
        if time.ticks_diff(time.ticks_ms(), due) >= 0:
            print("NTP: resync…")
            if ntp_sync():
                due = ticks_add(time.ticks_ms(), RESYNC_INTERVAL_MS + _rand_jitter_ms())
                print("NTP: OK; next ~24h")
            else:
                due = ticks_add(time.ticks_ms(), 60*60*1000 + (MAX_JITTER_MS//6))
                print("NTP: FAIL; retry ~1h")
def start_ntp_thread():
    try:
        _thread.start_new_thread(ntp_resync_loop, ())
        print("NTP thread started.")
    except Exception as e:
        print("NTP thread error:", e)
# ───────────────────────────── networking: wifi ───────────────────────────────
def wifi_connect(timeout_s=30):
    global wifi_connected
    WLAN.active(True)
    if WLAN.isconnected():
        try: WLAN.disconnect()
        except Exception: pass
        time.sleep(0.2)
    print("WiFi: connecting to '%s'…" % WIFI_SSID)
    WLAN.connect(WIFI_SSID, WIFI_PASSWORD)
    blink=False; t=timeout_s
    while not WLAN.isconnected() and t>0:
        set_led('blue' if blink else 'off'); blink=not blink
        time.sleep(0.5); t-=0.5
        st=WLAN.status()
        if st in (network.STAT_WRONG_PASSWORD, network.STAT_NO_AP_FOUND):
            print("WiFi error status:", st); set_led('red'); return None
    if WLAN.isconnected():
        wifi_connected=True
        ip,mask,gw,dns=WLAN.ifconfig()
        print("WiFi: %s  GW:%s  DNS:%s"%(ip,gw,dns)); set_led('green'); return ip
    try: WLAN.config(reconnects=10)   # auto-retry association
    except Exception: pass
    # Some firmwares expose power-save control (pm); if present, disabling can help:
    try: WLAN.config(pm=0)            # reduce modem sleep drops (if supported)
    except Exception: pass
    print("WiFi: failed. status=", WLAN.status()); set_led('red'); return None
# ───────────────────────────── discovery (UDP) ────────────────────────────────
def get_device_id():
    if DEVICE_ID: return DEVICE_ID
    mac = WLAN.config('mac')
    return "ATOM3U-" + ''.join('{:02x}'.format(b) for b in mac)
    
def discovery_loop():
    """Robust UDP discovery service that auto-recovers from Wi-Fi resets/IP changes."""
    while True:
        try:
            # Wait for Wi-Fi before binding
            while not WLAN.isconnected():
                time.sleep_ms(500)

            ip, _, _, _ = WLAN.ifconfig()
            mac = WLAN.config('mac')
            mac_str = ':'.join('{:02x}'.format(b) for b in mac)
            dev_id = get_device_id()

            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try: sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            except Exception: pass
            try: sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except Exception: pass
            sock.bind(('', DISCOVERY_PORT))
            sock.setblocking(False)

            poller = select.poll()
            poller.register(sock, select.POLLIN)

            print("Discovery: UDP %d (IP %s)" % (DISCOVERY_PORT, ip))
            last_ip = ip

            # ── inner loop: serve requests; rebuild on network changes ──
            while True:
                # If Wi-Fi dropped or IP changed, rebuild the socket
                if not WLAN.isconnected():
                    raise OSError(errno.ENETDOWN)
                cur_ip = WLAN.ifconfig()[0]
                if cur_ip != last_ip:
                    raise OSError(errno.EIO)  # force rebuild on IP change

                # Poll for up to 1s; handle transient poll errors
                try:
                    events = poller.poll(1000)
                except OSError as e:
                    err = getattr(e, 'errno', None)
                    if err in (errno.EIO, errno.ENETDOWN, errno.ENETUNREACH):
                        print("Discovery: poll net change (%s); rebuilding…" % err)
                        break
                    time.sleep_ms(50)
                    continue

                if not events:
                    continue

                # Receive
                try:
                    data, addr = sock.recvfrom(1024)
                except OSError as e:
                    err = getattr(e, 'errno', None)
                    if err in (errno.EAGAIN, errno.ETIMEDOUT):
                        continue
                    if err in (errno.EIO, errno.ENETDOWN, errno.ENETUNREACH, errno.ECONNRESET):
                        print("Discovery: recv error (%s); rebuilding…" % err)
                        break
                    print("Discovery: recv err", err); time.sleep_ms(50); continue

                # Parse and reply
                try:
                    req = json.loads(data.decode('utf-8', 'ignore'))
                    if 'discover' not in req:
                        continue
                except Exception:
                    continue

                ip_now = WLAN.ifconfig()[0]
                resp = {
                    "type": DEVICE_TYPE,
                    "model": MODEL,
                    "mac": mac_str,
                    "deviceId": dev_id,
                    "on_time": time.ticks_ms() // 1000,
                    "on_time_ms": int(time.ticks_ms()),
                    "timestamp_ms": now_epoch_ms(),
                    "timestamp_iso": now_iso8601_ms(),
                    "m5_device_type": "environmental_sensor",
                    "m5_sensor_types": ["temperature", "humidity", "pressure"],
                    "m5_api_port": HTTP_PORT,
                    "m5_auth_required": True,
                    "m5_endpoints": ["/", "/sensors", "/config"],
                    "m5_ip": ip_now or "unknown",
                    "m5_tags": device_tags,
                }

                try:
                    sock.sendto(json.dumps(resp).encode('utf-8'), addr)
                except OSError as e:
                    err = getattr(e, 'errno', None)
                    if err in (errno.EAGAIN, errno.ETIMEDOUT):
                        continue
                    if err in (errno.EIO, errno.ENETDOWN, errno.ENETUNREACH, errno.ECONNRESET, errno.EPIPE):
                        print("Discovery: send error (%s); rebuilding…" % err)
                        break
                    print("Discovery: send err", err); continue

            # ── teardown & retry ──
            try: poller.unregister(sock)
            except Exception: pass
            try: sock.close()
            except Exception: pass
            time.sleep_ms(250)  # brief backoff before rebind

        except Exception as e:
            # Any unexpected error: log and try again
            print("Discovery: unexpected error:", e)
            time.sleep_ms(500)


def start_discovery_thread():
    try:
        _thread.start_new_thread(discovery_loop, ())
        print("Discovery thread started.")
    except Exception as e:
        print("Discovery thread error:", e)
# ───────────────────────────── sensors ────────────────────────────────────────
def read_sensors():
    acquired = False
    try:
        if _i2c_lock:
            t0 = time.ticks_ms()
            while not _i2c_lock.acquire(0):
                if time.ticks_diff(time.ticks_ms(), t0) > 800:  # ~0.8s
                    return False, {"error": "i2c lock timeout"}
                time.sleep_ms(5)
            acquired = True
        t = env_unit.read_temperature()
        print(t)
        h = env_unit.read_humidity()
        p = env_unit.read_pressure()
        return True, {
            "temperature_c": round(t,2),
            "temperature_f": round((t*9/5)+32,2),
            "humidity": round(h,2),
            "pressure_pa": round(p,2),
            "pressure_hpa": round(p/100.0,2),
        }
    except Exception as e:
        log("Sensor error:", e)
        return False, {"error": str(e)}
    finally:
        if acquired:
            try:
                _i2c_lock.release()
            except Exception:
                pass
def _read_sensors_once():
    """Read ENV-III via the global env_unit. Raises on failure."""
    # Optional: serialize I2C; harmless even if single-threaded
    acquired = False
    try:
        if _i2c_lock:
            t0 = time.ticks_ms()
            while not _i2c_lock.acquire(0):
                if time.ticks_diff(time.ticks_ms(), t0) > 800:
                    raise RuntimeError("i2c lock timeout")
                time.sleep_ms(5)
            acquired = True
        t = env_unit.read_temperature()
        h = env_unit.read_humidity()
        p = env_unit.read_pressure()
        return {
            "temperature_c": round(t, 2),
            "temperature_f": round((t * 9.0 / 5.0) + 32.0, 2),
            "humidity": round(h, 2),
            "pressure_pa": round(p, 2),
            "pressure_hpa": round(p / 100.0, 2),
        }
    finally:
        if acquired:
            try: _i2c_lock.release()
            except Exception: pass

def _sensor_poller(period_ms=300, warmup_reads=1):
    global _latest, _latest_ts, _sensor_err
    # Optional warmup to wake chips after boot
    for _ in range(max(0, warmup_reads)):
        try:
            _ = _read_sensors_once()
            time.sleep_ms(200)
        except Exception:
            time.sleep_ms(200)
    while True:
        try:
            data = _read_sensors_once()
            _latest = data
            _latest_ts = time.ticks_ms()
            _sensor_err = None
        except Exception as e:
            _sensor_err = str(e)
            # keep previous _latest so HTTP still has something to return
        time.sleep_ms(period_ms)
def start_sensor_poller():
    try:
        _thread.start_new_thread(_sensor_poller, ())
        print("Sensor poller started.")
    except Exception as e:
        print("Failed to start sensor poller:", e)
# ───────────────────────────── http: auth + routes ────────────────────────────
def _unauth():
    return jresp(
        {"error": "Authentication required"},
        401,
        {'WWW-Authenticate': 'Basic realm="M5AtomS3U Sensor"'},
    )
def require_basic_auth(fn):
    def wrapper(request, *args, **kwargs):
        auth = request.headers.get('Authorization', '')
        if auth.startswith('Basic '):
            try:
                import ubinascii as b64
            except Exception:
                import binascii as b64
            try:
                user, pw = b64.a2b_base64(auth[6:]).decode().split(':', 1)
                if user == AUTH_USERNAME and pw == AUTH_PASSWORD:
                    return fn(request, *args, **kwargs)
            except Exception:
                pass
        return _unauth()
    return wrapper
def q_getlist(args, key):
    # Microdot's args is a MultiDict on some versions (has getlist).
    if hasattr(args, 'getlist'):
        return args.getlist(key)
    v = args.get(key)
    if v is None: return []
    return v if isinstance(v, list) else [v]
@app.get('/')
@require_basic_auth
def root(request):
    ip,_,_,_ = WLAN.ifconfig()
    payload = {
        "device": DEVICE_TYPE,
        "model": MODEL,
        "device_id": get_device_id(),
        "ip": ip,
        "wifi_connected": wifi_connected,
        "uptime_ms": time.ticks_ms(),
        "free_memory": gc.mem_free(),
        "timestamp_ms": now_epoch_ms(),
        "timestamp_iso": now_iso8601_ms(),
        "tags": device_tags,
        "endpoints": ["/","/sensors","/config"],
    }
    return jresp(payload)
@app.get('/sensors')
@require_basic_auth
def sensors(request):
     # Snapshot cache
    data = _latest
    ts   = _latest_ts
    errt = _sensor_err
    # Nothing yet? Still warming up.
    if data is None:
        return _jresp({
            "device": DEVICE_TYPE,
            "model": MODEL,
            "device_id": get_device_id(),
            "timestamp_ms": now_epoch_ms(),
            "timestamp_iso": now_iso8601_ms(),
            "tags": device_tags,
            "status": "warming_up",
            "error": errt or "no data yet",
        }, 503)
    # Serve cached reading
    payload = {
        "device": DEVICE_TYPE,
        "model": MODEL,
        "device_id": get_device_id(),
        "timestamp_ms": now_epoch_ms(),
        "timestamp_iso": now_iso8601_ms(),
        "tags": device_tags,
        "sample_age_ms": int(time.ticks_diff(time.ticks_ms(), ts)),
    }
    payload.update(data)
    # If the last poll failed, surface it but still return 200 with stale data
    if errt:
        payload["last_error"] = errt
    return jresp(payload, 200)


@app.route('/config', methods=['GET','POST'])
@require_basic_auth
def config(request):
    updated = False
    q = request.args or {}
    # query: tag=key:value (repeatable), del=key[,key2], clear=true
    if 'tag' in q:
        kv={}
        for item in q_getlist(q, 'tag'):
            if isinstance(item, bytes): item=item.decode()
            if ':' in item:
                k,v=item.split(':',1); kv[k]=v
        updated |= tags_set_many(kv)
    if 'del' in q:
        dels = q.get('del')
        if isinstance(dels, bytes): dels = dels.decode()
        dels = dels.split(',') if isinstance(dels, str) else []
        updated |= tags_delete(dels)
    if str(q.get('clear','')).lower() in ('1','true','yes'):
        tags_clear(); updated = True
    # JSON body: {"tags": {...}, "delete":[...], "clear":true}
    if request.method == 'POST':
        try:
            j = request.json or {}
            if isinstance(j.get('tags'), dict):
                updated |= tags_set_many(j['tags'])
            if isinstance(j.get('delete'), list):
                updated |= tags_delete(j['delete'])
            if j.get('clear') is True:
                tags_clear(); updated = True
        except Exception:
            pass
    payload = {
        "device": DEVICE_TYPE, "model": MODEL, "device_id": get_device_id(),
        "status": "ok", "updated": bool(updated),
        "timestamp_ms": now_epoch_ms(), "timestamp_iso": now_iso8601_ms(),
        "tags": device_tags, "persist": "nvs" if _nvs else "file"
    }
    return jresp(payload)
# ───────────────────────────── main / threads ─────────────────────────────────
def start_http_thread():
    def _run():
        print("HTTP: :%d → [/  /sensors  /config]" % HTTP_PORT)
        # Microdot blocks; run it in this thread
        app.run(host='0.0.0.0', port=HTTP_PORT, debug=False)
    try:
        _thread.start_new_thread(_run, ())
        print("HTTP thread started.")
    except Exception as e:
        print("HTTP thread error:", e)

def btn_loop():
  while True:
    M5.update()
    if BtnA.wasPressed():
      if _latest:
        d=_latest
        print("T %.2fC (%.2fF) H %.2f%% P %.2f hPa" %
              (d["temperature_c"], d["temperature_f"], d["humidity"], d["pressure_hpa"]))
      else:
          print("No reading yet.")
      set_led('white'); time.sleep(0.1); set_led('green')
    time.sleep(0.01)


def start_btn_thread():
    try:
        _thread.start_new_thread(btn_loop, ())
        print("Button thread started.")
    except Exception as e:
        print("Button thread error:", e)


def main():
    print("%s %s API (Microdot)" % (DEVICE_TYPE, MODEL))
    print("Auth:", AUTH_USERNAME, "/", "*"*len(AUTH_PASSWORD))
    set_led('off'); time.sleep(0.1)
    load_tags()
    ok,data = read_sensors()
    print("Sensor:", "OK" if ok else ("Error: %s" % data.get("error","?")))
    set_led('green' if ok else 'red'); time.sleep(0.2); set_led('off')
    ip = wifi_connect()
    if not ip:
        print("No WiFi → exit"); set_led('red'); return
    
    ntp_sync()
    start_sensor_poller()
    start_ntp_thread()
    start_discovery_thread()
    start_http_thread()
    #start_btn_thread()  # optional; keeps button UX responsive
    # keep main alive (threads do the work)
    while True:
        time.sleep(1)
def cleanup():
    set_led('off')
if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("Fatal:", e); set_led('red')
    finally:
        cleanup()
