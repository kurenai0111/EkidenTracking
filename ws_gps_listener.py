#!/usr/bin/python3
import os
import sys
import json
import time
import signal
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, Set

import boto3
import websocket
import requests

from course_manager import course_manager
from gps_corrector import GPSCorrector, GPSPoint

# =========================
# 環境変数ファイルを最初に読み込み
# =========================
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def load_env_file(paths=None):
    """環境変数ファイルを読み込む（複数パスをフォールバック）"""
    if paths is None:
        paths = [
            os.path.join(SCRIPT_DIR, "ekiden.env"),  # ローカル（優先）
            os.path.join(SCRIPT_DIR, "sample_ekiden.env"),  # サンプル
            "/etc/ekiden.env",  # システム
        ]

    for path in paths:
        if os.path.exists(path):
            print(f"ENV loading from {path}")
            try:
                with open(path, "r", encoding="utf-8") as f:
                    count = 0
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        v = v.strip().strip('"').strip("'")
                        os.environ[k.strip()] = v
                        count += 1
                        # デバッグ: 重要な環境変数だけ表示
                        if k.strip() in ["WS_ENDPOINT", "WS_API_KEY", "DDB_TABLE", "AWS_REGION"]:
                            if k.strip() == "WS_API_KEY":
                                print(f"ENV set {k.strip()}={v[:5]}...{v[-5:]} (length={len(v)})")
                            else:
                                print(f"ENV set {k.strip()}={v}")
                    print(f"ENV loaded {count} variables")
                    return
            except Exception as e:
                print(f"ENV ERROR: {e}")
                continue

    print(f"ENV file not found in any of: {paths}")

# 環境変数を最初にロード
load_env_file()

# =========================
# 設定（環境変数）
# =========================
WS_ENDPOINT = os.getenv("WS_ENDPOINT", "wss://mq-bridge.lyncs.jp/v1")
WS_API_KEY  = os.getenv("WS_API_KEY", "")

DDB_TABLE   = os.getenv("DDB_TABLE", "EkidenGpsData")
AWS_REGION  = os.getenv("AWS_REGION", "ap-northeast-1")

FORWARD_API_URL     = os.getenv("FORWARD_API_URL", "")
FORWARD_API_TIMEOUT = float(os.getenv("FORWARD_API_TIMEOUT", "2.0"))

# =========================
# IMEI → 名前マッピング読込
# =========================
NAME_MAP_PATHS = [
    os.path.join(SCRIPT_DIR, "device_name_map.json"),  # ローカル（優先）
    os.path.join(SCRIPT_DIR, "sample_device_name_map.json"),  # サンプル
    "/opt/ekiden/device_name_map.json",  # システム
]
DEVICE_NAME_MAP = {}


def load_device_name_map():
    global DEVICE_NAME_MAP
    for path in NAME_MAP_PATHS:
        try:
            with open(path, "r", encoding="utf-8") as f:
                DEVICE_NAME_MAP = json.load(f)
            print(f"NAME_MAP loaded {len(DEVICE_NAME_MAP)} entries from {path}")
            return
        except FileNotFoundError:
            continue
        except Exception as e:
            print(f"NAME_MAP load error from {path}: {e}")
            continue

    print(f"NAME_MAP file not found in any of: {NAME_MAP_PATHS}")
    DEVICE_NAME_MAP = {}


def get_display_name(imei: str) -> str:
    key = str(imei)
    entry = DEVICE_NAME_MAP.get(key, {})
    if isinstance(entry, dict):
        return entry.get("name", key)
    return str(entry)


# デバイスマップを最初に読み込み
load_device_name_map()

# IMEIリストの設定
# 1. device_name_map.jsonからenabled=trueのIMEIを読み込み
IMEI_LIST: Set[str] = set()

for imei, info in DEVICE_NAME_MAP.items():
    if isinstance(info, dict) and info.get("enabled", False):
        IMEI_LIST.add(imei)

print(f"IMEI_LIST loaded from device_name_map.json: {len(IMEI_LIST)} devices")

# 2. 環境変数からも追加可能（オプション）
IMEI_LIST_STR = os.getenv("IMEI_LIST", "")
if IMEI_LIST_STR:
    for imei in IMEI_LIST_STR.split(","):
        if imei.strip():
            IMEI_LIST.add(imei.strip())
    print(f"IMEI_LIST added from env: {IMEI_LIST}")

# 3. コマンドライン引数からも追加可能（オプション）
if len(sys.argv) > 1:
    for arg in sys.argv[1:]:
        IMEI_LIST.add(arg.strip())
    print(f"IMEI_LIST added from args: {IMEI_LIST}")

if not IMEI_LIST:
    print("ERROR: No enabled IMEI found in device_name_map.json")
    print("Please set 'enabled: true' for at least one device in /opt/ekiden/device_name_map.json")
    sys.exit(1)

SET_TOPIC_TEMPLATE   = os.getenv("SET_TOPIC_TEMPLATE", "gps/ns01/set/{imei}")
SET_COMMAND_PAYLOAD  = os.getenv("SET_COMMAND_PAYLOAD", "REPORT,5*")

# 各デバイスの状態管理
device_state: Dict[str, dict] = {}

# =========================
# DynamoDB 初期化
# =========================
ddb = boto3.resource("dynamodb", region_name=AWS_REGION)
ddb_table = ddb.Table(DDB_TABLE)

LATEST_TABLE = os.getenv("LATEST_TABLE", "EkidenLatestPosition")
latest_table = ddb.Table(LATEST_TABLE)


# ================================
# GPS補正システムの初期化
# ================================
gps_corrector = GPSCorrector(max_history=10)

def update_corrector_course():
    """アクティブなコースをGPSCorrectorに設定"""
    global gps_corrector

    try:
        if hasattr(course_manager, 'active_course') and course_manager.active_course:
            course_points = [
                (float(point['lat']), float(point['lon']))
                for point in course_manager.active_course['points']
            ]
            gps_corrector.course_points = course_points
            print(f"[GPS CORRECTOR] Course updated: {len(course_points)} points")
        else:
            gps_corrector.course_points = []
            print(f"[GPS CORRECTOR] Course disabled")
    except Exception as e:
        print(f"[GPS CORRECTOR] Error updating course: {e}")
        gps_corrector.course_points = []

# 初期化時にコースを読み込む
update_corrector_course()


# =========================
# sessionId 管理
# =========================
SESSION_FILE = "/tmp/ws_gps_listener_session.txt"
session_id = None
first_data_received = False
start_time = None


def load_session_id():
    """前回のWebSocket sessionId をファイルから読み込み"""
    global session_id
    try:
        with open(SESSION_FILE, "r") as f:
            sid = f.read().strip()
            if sid:
                session_id = sid
                print(f"SESSION loaded sessionId={session_id}")
    except FileNotFoundError:
        print(f"SESSION no previous session file")
        pass


def save_session_id(new_session_id: str):
    """今回の sessionId をファイルに保存"""
    global session_id
    session_id = new_session_id
    try:
        with open(SESSION_FILE, "w") as f:
            f.write(new_session_id.strip())
        print(f"SESSION saved sessionId={new_session_id}")
    except Exception as e:
        print(f"SESSION failed to save: {e}")


# =========================
# メッセージパーサ
# =========================
def parse_start_message(text: str) -> dict:
    parts = text.split(",")
    if len(parts) < 5:
        return {"type": "start", "raw": text}

    return {
        "type": "start",
        "device_model": parts[0],
        "profile": parts[1],
        "modem_fw": parts[2],
        "carrier": parts[3],
        "iccid": parts[4],
        "raw": text,
    }


def _to_float_safe(v: str):
    if v is None:
        return None

    s = v.strip()
    if not s:
        return None

    star_idx = s.find("*")
    if star_idx != -1:
        s = s[:star_idx]

    s = s.strip()
    if not s:
        return None

    try:
        return float(s)
    except ValueError:
        return None


def parse_data_message(text: str) -> dict:
    parts = text.split(",")
    if len(parts) < 8:
        return {"type": "data", "raw": text}

    seq     = parts[0]
    kind    = parts[1]
    reason  = parts[2].rstrip("*")
    time_s  = parts[3].rstrip("*")

    lat_raw = parts[4]
    lat_dir = parts[5]
    lon_raw = parts[6]
    lon_dir = parts[7]

    lat = _to_float_safe(lat_raw)
    lon = _to_float_safe(lon_raw)

    if lat is not None and lat_dir == "S":
        lat = -lat
    if lon is not None and lon_dir == "W":
        lon = -lon

    # 追加情報を取得（GPS衛星数・電波状況・供給電圧）
    satellites = parts[8] if len(parts) > 8 else "N/A"
    signal_quality = parts[9] if len(parts) > 9 else "N/A"
    battery = parts[11].rstrip("*") if len(parts) > 11 else "N/A"

    return {
        "type": "data",
        "seq": seq,
        "kind": kind,
        "reset_reason": reason,
        "time_hhmmss": time_s,
        "lat_raw": lat_raw,
        "lat_dir": lat_dir,
        "lon_raw": lon_raw,
        "lon_dir": lon_dir,
        "lat": lat,
        "lon": lon,
        "satellites": satellites,
        "signal_quality": signal_quality,
        "battery": battery,
        "raw": text,
    }


# =========================
# DynamoDB 保存（GPS補正対応）
# =========================
def save_start_to_dynamodb(topic: str, parsed: dict, imei: str):
    now = datetime.now(timezone.utc)
    ts_epoch_ms = int(now.timestamp() * 1000)

    item = {
        "device_imei": str(imei),
        "ts": Decimal(str(ts_epoch_ms)),
        "topic": topic,
        "msg_type": "start",
        "device_model": parsed.get("device_model"),
        "profile": parsed.get("profile"),
        "modem_fw": parsed.get("modem_fw"),
        "carrier": parsed.get("carrier"),
        "iccid": parsed.get("iccid"),
        "raw": parsed.get("raw"),
    }

    item = {k: v for k, v in item.items() if v is not None}

    try:
        ddb_table.put_item(Item=item)
        print(f"[{imei}] DDB START put_item OK ts={ts_epoch_ms}")
    except Exception as e:
        print(f"[{imei}] DDB START put_item ERROR: {e}")


def save_gps_to_dynamodb(topic: str, parsed: dict, imei: str,
                         corrected_point, correction_type: str,
                         correction_reason: str, speed_info: dict) -> int:
    """
    GPSデータをDynamoDBに保存（補正前後の両方を保存）

    Args:
        topic: MQTTトピック
        parsed: パース済みGPSデータ
        imei: デバイスIMEI
        corrected_point: 補正後のGPSPoint（Noneの場合は補正失敗）
        correction_type: 補正タイプ
        correction_reason: 補正理由
        speed_info: 速度情報

    Returns:
        int: タイムスタンプ（エポックミリ秒）
    """
    now = datetime.now(timezone.utc)
    ts_epoch_ms = int(now.timestamp() * 1000)

    # 元のGPSデータ
    original_lat = parsed.get("lat")
    original_lon = parsed.get("lon")
    lat_raw = parsed.get("lat_raw")
    lon_raw = parsed.get("lon_raw")
    raw = parsed.get("raw")

    # 補正後のGPSデータ
    corrected_lat = None
    corrected_lon = None
    if corrected_point:
        corrected_lat = corrected_point.lat
        corrected_lon = corrected_point.lon

    item = {
        "device_imei": str(imei),
        "ts": Decimal(str(ts_epoch_ms)),
        "topic": topic,
        "msg_type": "data",
        "seq": parsed.get("seq"),
        "reset_reason": parsed.get("reset_reason"),
        "time_hhmmss": parsed.get("time_hhmmss"),
        "lat_raw": lat_raw,
        "lon_raw": lon_raw,
        "raw": raw,

        # GPS補正情報
        "correction_type": correction_type,
        "correction_reason": correction_reason[:200] if correction_reason else None,

        # 速度情報（駅伝用）
        "instant_speed_kmh": Decimal(str(round(speed_info.get("instant_speed", 0), 2))),
        "smoothed_speed_kmh": Decimal(str(round(speed_info.get("smoothed_speed", 0), 2))),
        "is_sprint": speed_info.get("is_sprint", False),
        "acceleration": Decimal(str(round(speed_info.get("acceleration", 0), 2))),
    }

    # 元の座標
    if original_lat is not None:
        item["original_lat"] = Decimal(str(original_lat))
    if original_lon is not None:
        item["original_lon"] = Decimal(str(original_lon))

    # 補正後の座標（メイン座標として使用）
    if corrected_lat is not None:
        item["lat"] = Decimal(str(corrected_lat))
    if corrected_lon is not None:
        item["lon"] = Decimal(str(corrected_lon))

    item = {k: v for k, v in item.items() if v is not None}

    try:
        ddb_table.put_item(Item=item)

        # ログ出力
        if corrected_lat and corrected_lon:
            if correction_type != "none":
                print(f"[{imei}] DDB DATA put_item OK ts={ts_epoch_ms}")
                print(f"[{imei}]   Original: lat={original_lat:.6f}, lon={original_lon:.6f}")
                print(f"[{imei}]   Corrected: lat={corrected_lat:.6f}, lon={corrected_lon:.6f}")
                print(f"[{imei}]   Correction: {correction_type} - {correction_reason}")
            else:
                print(f"[{imei}] DDB DATA put_item OK ts={ts_epoch_ms}, lat={corrected_lat}, lon={corrected_lon}")
        else:
            print(f"[{imei}] DDB DATA put_item OK (no correction) ts={ts_epoch_ms}")

        # 速度情報のログ
        if speed_info.get("is_sprint"):
            print(f"[{imei}] SPRINT DETECTED! Speed={speed_info['instant_speed']:.1f}km/h, Accel={speed_info['acceleration']:.1f}")
        elif speed_info.get("instant_speed", 0) > 0:
            print(f"[{imei}] Speed: {speed_info['instant_speed']:.1f}km/h (smoothed: {speed_info['smoothed_speed']:.1f}km/h)")

    except Exception as e:
        print(f"[{imei}] DDB DATA put_item ERROR: {e}")

    return ts_epoch_ms


def save_latest_position(imei: str, lat, lon, ts_epoch_ms: int,
                        correction_type: str = None, speed_info: dict = None):
    """
    最新位置を保存（補正後の座標を使用）

    Args:
        imei: デバイスIMEI
        lat: 緯度（補正済み）
        lon: 経度（補正済み）
        ts_epoch_ms: タイムスタンプ
        correction_type: 補正タイプ
        speed_info: 速度情報
    """
    if lat is None or lon is None:
        return

    item = {
        "device_imei": str(imei),
        "ts": Decimal(str(ts_epoch_ms)),
        "lat": Decimal(str(lat)),
        "lon": Decimal(str(lon)),
        "name": get_display_name(imei),
        "updated_at": Decimal(str(int(time.time() * 1000))),
    }

    # 補正情報を追加
    if correction_type:
        item["correction_type"] = correction_type

    # 速度情報を追加
    if speed_info:
        item["current_speed_kmh"] = Decimal(str(round(speed_info.get("instant_speed", 0), 2)))
        item["is_sprint"] = speed_info.get("is_sprint", False)

    try:
        latest_table.put_item(Item=item)
        print(f"[{imei}] LATEST put_item OK ts={ts_epoch_ms}, lat={lat}, lon={lon}, name={item['name']}")
    except Exception as e:
        print(f"[{imei}] LATEST put_item ERROR: {e}")


def send_position_to_singular(imei: str, lat, lon):
    if not FORWARD_API_URL:
        return
    if lat is None or lon is None:
        return

    name = str(imei)

    payload = {
        "name": name,
        "lat": float(lat),
        "lon": float(lon),
    }

    print(f"[{imei}] FORWARD SENDING payload={payload}")

    try:
        resp = requests.put(
            FORWARD_API_URL,
            json=payload,
            timeout=FORWARD_API_TIMEOUT,
        )
        print(f"[{imei}] FORWARD PUT status={resp.status_code}")
    except Exception as e:
        print(f"[{imei}] FORWARD ERROR: {e}")


def extract_imei_from_topic(topic: str) -> str:
    try:
        return topic.split("/")[-1]
    except Exception:
        return ""


# =========================
# モニタリング（自動送信なし）
# =========================
def monitor_device_interval(imei: str, parsed: dict):
    """
    デバイスの受信間隔をモニタリング
    戻り値: True = 重複, False = 重複ではない
    """
    now = time.time()
    seq = parsed.get("seq")
    time_hhmmss = parsed.get("time_hhmmss")

    state = device_state.get(imei)
    if state is None:
        device_state[imei] = {
            "last_rx_time": now,
            "last_seq": seq,
            "last_time_hhmmss": time_hhmmss,
        }
        print(f"[{imei}] MONITOR init")
        return False

    last_rx = state.get("last_rx_time")
    last_seq = state.get("last_seq")
    last_time = state.get("last_time_hhmmss")

    is_duplicate = False

    if last_rx is not None:
        delta = now - last_rx
        print(f"[{imei}] MONITOR interval={delta:.1f}s")

        # 完全な重複チェック
        if seq == last_seq and time_hhmmss == last_time:
            print(f"[{imei}] MONITOR DUPLICATE DATA detected: seq={seq}, time={time_hhmmss}")
            is_duplicate = True

    # 重複でない場合のみ状態を更新
    if not is_duplicate:
        state["last_rx_time"] = now
        state["last_seq"] = seq
        state["last_time_hhmmss"] = time_hhmmss

    return is_duplicate


# =========================
# 手動SET送信
# =========================
current_ws = None


def send_set_command(ws, imei: str, payload: str = None):
    if payload is None:
        payload = SET_COMMAND_PAYLOAD

    topic = SET_TOPIC_TEMPLATE.format(imei=imei)
    msg = {
        "action": "publish",
        "topic": topic,
        "message": payload,
    }

    try:
        ws.send(json.dumps(msg))
        print(f"[{imei}] MANUAL SET Sent topic={topic}, payload={payload}")
    except Exception as e:
        print(f"[{imei}] MANUAL SET ERROR: {e}")


def signal_handler_set_command(sig, frame):
    """USR1シグナルで全デバイスにSETコマンド送信"""
    global current_ws
    if current_ws is None:
        print(f"SIGNAL WebSocket not connected")
        return

    print(f"SIGNAL Received USR1, sending SET command to all devices")
    for imei in IMEI_LIST:
        send_set_command(current_ws, imei)


# =========================
# WebSocket ハンドラ（GPS補正統合）
# =========================
def handle_gps_message(ws, topic: str, message_raw):
    global first_data_received, start_time

    print(f"GPS RAW topic={topic}, message={message_raw}")

    if not isinstance(message_raw, str):
        message_raw = str(message_raw)

    imei = extract_imei_from_topic(topic)

    # このIMEIが監視対象かチェック
    if imei not in IMEI_LIST:
        print(f"[{imei}] SKIPPED - not in IMEI_LIST")
        return

    parsed = parse_data_message(message_raw)

    if not parsed:
        print(f"[{imei}] PARSE FAILED")
        return

    # 初回データ受信時刻を記録
    if not first_data_received and start_time:
        elapsed = time.time() - start_time
        print(f"")
        print(f"==========================================")
        print(f"First GPS data received after {elapsed:.1f} seconds!")
        print(f"==========================================")
        print(f"")
        first_data_received = True

    # 正しいキー名を使用
    seq = parsed.get('seq')
    time_str = parsed.get('time_hhmmss')
    original_lat = parsed.get('lat')
    original_lon = parsed.get('lon')
    sat = parsed.get('satellites')
    sq = parsed.get('signal_quality')
    bat = parsed.get('battery')

    # 重複チェック
    is_duplicate = monitor_device_interval(imei, parsed)
    if is_duplicate:
        print(f"[{imei}] SKIPPED duplicate data")
        return

    # ==========================================
    # GPS補正処理
    # ==========================================
    if original_lat is None or original_lon is None:
        print(f"[{imei}] SKIPPED invalid GPS data (lat/lon is None)")
        return

    # 現在のタイムスタンプ
    ts_epoch_ms = int(time.time() * 1000)

    # GPSポイント作成
    gps_point = GPSPoint(
        lat=original_lat,
        lon=original_lon,
        timestamp=ts_epoch_ms,
        accuracy=None,  # GPS端末から精度情報が来ない場合
        speed=None
    )

    # GPS位置補正
    corrected_point, correction_type, correction_reason, speed_info = \
        gps_corrector.correct_position(imei, gps_point)

    # データロスの場合は保存しない
    if corrected_point is None:
        print(f"[{imei}] GPS DATA LOSS: {correction_reason}")
        return

    # 補正後の座標
    corrected_lat = corrected_point.lat
    corrected_lon = corrected_point.lon

    # ==========================================
    # DynamoDB保存（補正前後の両方を保存）
    # ==========================================
    save_gps_to_dynamodb(
        topic, parsed, imei,
        corrected_point, correction_type, correction_reason, speed_info
    )

    # 最新位置保存（補正後の座標を使用）
    save_latest_position(imei, corrected_lat, corrected_lon, ts_epoch_ms,
                        correction_type, speed_info)

    # 外部API転送（補正後の座標を使用）
    send_position_to_singular(imei, corrected_lat, corrected_lon)

    # ログ出力（gps_manager.pyで検出される形式）
    print(f"[{imei}] GPS PARSED seq={seq}, time={time_str}, lat={corrected_lat}, lon={corrected_lon}, sat={sat}, sq={sq}, bat={bat}")

    # 補正情報のログ
    if correction_type != "none":
        print(f"[{imei}] GPS CORRECTION: {correction_type} - {correction_reason}")
        print(f"[{imei}]   Original: ({original_lat:.6f}, {original_lon:.6f})")
        print(f"[{imei}]   Corrected: ({corrected_lat:.6f}, {corrected_lon:.6f})")
        distance_moved = gps_corrector.calculate_distance(
            original_lat, original_lon, corrected_lat, corrected_lon
        )
        print(f"[{imei}]   Distance corrected: {distance_moved:.1f}m")


def make_url():
    """
    WebSocket接続URLを生成
    sessionIdがあれば、クエリパラメータとして付与（PowerShellスクリプト準拠）
    """
    global session_id
    base_url = WS_ENDPOINT

    if session_id:
        # セッション再開用のURL
        url = f"{base_url}?sessionId={session_id}"
        print(f"URL Reconnecting with sessionId: {session_id}")
        return url
    else:
        # 初回接続
        return base_url


def run_once():
    global current_ws, start_time
    url = make_url()

    print(f"==========================================")
    print(f"WebSocket Connection Attempt")
    print(f"  URL: {url}")
    print(f"  API Key length: {len(WS_API_KEY)}")
    print(f"  API Key preview: {WS_API_KEY[:5]}...{WS_API_KEY[-5:] if len(WS_API_KEY) > 10 else ''}")
    print(f"  Monitoring {len(IMEI_LIST)} devices: {IMEI_LIST}")
    print(f"  GPS Correction: {'ENABLED' if gps_corrector.course_points else 'DISABLED'}")
    if gps_corrector.course_points:
        print(f"  Course points: {len(gps_corrector.course_points)}")
    print(f"==========================================")

    try:
        ws = websocket.WebSocketApp(
            url,
            header=[f"X-API-Key: {WS_API_KEY}"],
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        current_ws = ws

        print(f"WebSocketApp created, calling run_forever()...")

        # タイムアウト設定を追加（PowerShellスクリプト準拠）
        ws.run_forever(ping_interval=30, ping_timeout=10)

    except Exception as e:
        print(f"EXCEPTION in run_once: {e}")
        import traceback
        traceback.print_exc()
    finally:
        current_ws = None
        print(f"run_forever() ended")


def on_open(ws):
    global start_time
    start_time = time.time()

    print(f"==========================================")
    print(f"OPEN Connected successfully!")
    print(f"==========================================")


def on_message(ws, message):
    print(f"<<<< MESSAGE RECEIVED >>>>")
    print(f"Raw message length: {len(message)}")

    try:
        msg = json.loads(message)
        mtype = msg.get("type")
        print(f"Message type: {mtype}")
    except Exception as e:
        print(f"PARSE ERROR: not JSON - {e}")
        return

    if mtype == "connected":
        sid = msg.get("sessionId")
        print(f"CONNECTED - sessionId: {sid}")
        if sid:
            save_session_id(sid)

        # 接続確立後に全デバイスをサブスクライブ
        for imei in IMEI_LIST:
            # データトピック（PowerShellスクリプトと同様にワイルドカード使用）
            data_topic = f"gps/ns01/+/{imei}"
            sub_msg = {"action": "subscribe", "topic": data_topic}
            ws.send(json.dumps(sub_msg))
            print(f"SUBSCRIBE sent: {data_topic}")

    elif mtype == "subscribed":
        print(f"SUBSCRIBED topic={msg.get('topic')}")

    elif mtype == "published":
        print(f"PUBLISHED topic={msg.get('topic')}")

    elif mtype == "error":
        print(f"SERVER ERROR: {msg}")

    elif mtype == "message":
        topic = msg.get("topic")
        payload_raw = msg.get("message")

        # トピック判定を柔軟に（ワイルドカードに対応）
        if topic and "/data/" in topic:
            handle_gps_message(ws, topic, payload_raw)
        elif topic and "/start/" in topic:
            imei = extract_imei_from_topic(topic)
            if imei in IMEI_LIST:
                parsed = parse_start_message(str(payload_raw))
                print(f"[{imei}] START PARSED {parsed}")
                save_start_to_dynamodb(topic, parsed, imei)
            else:
                print(f"[{imei}] START SKIPPED - not in IMEI_LIST")
        else:
            print(f"NON-DATA MSG topic={topic}")
    else:
        print(f"UNKNOWN MESSAGE TYPE: {mtype}")


def on_error(ws, error):
    print(f"==========================================")
    print(f"ERROR")
    print(f"Error type: {type(error)}")
    print(f"Error message: {error}")
    print(f"==========================================")


def on_close(ws, code, msg):
    print(f"==========================================")
    print(f"CLOSE Connection closed")
    print(f"Close code: {code}")
    print(f"Close message: {msg}")
    print(f"==========================================")


# =========================
# メインループ
# =========================
if __name__ == "__main__":
    print(f"==========================================")
    print(f"GPS Listener Starting (with GPS Correction)")
    print(f"Python version: {sys.version}")
    print(f"Script path: {os.path.abspath(__file__)}")
    print(f"Working directory: {os.getcwd()}")
    print(f"Monitoring {len(IMEI_LIST)} devices:")
    for imei in sorted(IMEI_LIST):
        name = get_display_name(imei)
        print(f"  - {imei} ({name})")
    print(f"GPS Correction: {'ENABLED' if gps_corrector.course_points else 'DISABLED'}")
    if gps_corrector.course_points:
        print(f"Course points: {len(gps_corrector.course_points)}")
    print(f"==========================================")

    # WebSocketデバッグトレースを無効化（本番環境）
    websocket.enableTrace(False)

    # シグナルハンドラ設定
    signal.signal(signal.SIGUSR1, signal_handler_set_command)
    print(f"PID={os.getpid()}, monitoring {len(IMEI_LIST)} devices")

    # セッションIDを読み込み（再接続用）
    load_session_id()

    # 起動時の設定確認
    print(f"==========================================")
    print(f"Configuration:")
    print(f"  WS_ENDPOINT: {WS_ENDPOINT}")
    print(f"  WS_API_KEY: {WS_API_KEY[:5]}...{WS_API_KEY[-5:] if len(WS_API_KEY) > 10 else 'TOO_SHORT'} (len={len(WS_API_KEY)})")
    print(f"  DDB_TABLE: {DDB_TABLE}")
    print(f"  LATEST_TABLE: {LATEST_TABLE}")
    print(f"  AWS_REGION: {AWS_REGION}")
    print(f"  FORWARD_API_URL: {FORWARD_API_URL[:50] if FORWARD_API_URL else 'NOT SET'}...")
    print(f"  SESSION_ID: {session_id if session_id else 'None (first connection)'}")
    print(f"==========================================")

    # 再接続ループ（PowerShellスクリプト準拠）
    reconnect_count = 0
    max_reconnect = 100  # 無限ループ防止

    while reconnect_count < max_reconnect:
        try:
            print(f"========== CONNECTION ATTEMPT #{reconnect_count + 1} ==========")
            run_once()
            reconnect_count += 1
        except KeyboardInterrupt:
            print(f"\nEXIT KeyboardInterrupt")
            break
        except Exception as e:
            print(f"RUN ERROR: {e}")
            import traceback
            traceback.print_exc()
            reconnect_count += 1

        if reconnect_count < max_reconnect:
            print(f"RECONNECT wait 2s... (attempt {reconnect_count}/{max_reconnect})")
            time.sleep(2)

    if reconnect_count >= max_reconnect:
        print(f"ERROR: Maximum reconnection attempts ({max_reconnect}) reached")
        sys.exit(1)
