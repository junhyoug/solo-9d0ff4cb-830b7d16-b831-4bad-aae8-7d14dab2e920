"""本地样例交换机：32 位字节计数器模拟器。

- 后台线程按设定流量速率递增 32 位字节计数器（mod 2^32 回绕）；
- 低功耗演练模式（LPM）：用最多三笔突发代替持续流量，端口空闲超时
  休眠、来流量唤醒，只有实际发出的字节才进计数器（见 lpm.py）；
- /counter 返回当前计数、启动标识、运行时长（模拟网管查询面）；
- /control/* 为带外控制面，可模拟：设备重启、不应答、调整流量、
  低功耗演练配置，以及演练辅助（直接置计数器，用于构造回绕场景）。
"""
import threading
import time
import uuid

from flask import Flask, jsonify, request

from lpm import LpmEngine

MODULUS = 1 << 32
TICK_S = 0.05

app = Flask(__name__)
lock = threading.Lock()

sim = {
    "counter": 0.0,                  # 浮点累计值，返回时取整
    "traffic_bps": 200_000_000.0,    # 模拟端口流量（非 LPM 时生效）
    "boot_id": uuid.uuid4().hex[:8],
    "boot_mono": time.monotonic(),
    "silent_until": 0.0,             # 此 monotonic 时刻之前 /counter 不应答
    "last_tick": time.monotonic(),
    "lpm": None,                     # LpmEngine 实例；None 表示持续流量模式
}


def ticker():
    while True:
        time.sleep(TICK_S)
        with lock:
            now = time.monotonic()
            dt = now - sim["last_tick"]
            sim["last_tick"] = now
            eng = sim["lpm"]
            if eng is not None:
                # 低功耗演练：只有引擎实际发出的字节才进计数器
                sent = eng.tick(now)
                sim["counter"] = (sim["counter"] + sent) % MODULUS
            else:
                sim["counter"] = (sim["counter"] + sim["traffic_bps"] / 8.0 * dt) % MODULUS


def silent_remaining():
    return max(0.0, sim["silent_until"] - time.monotonic())


# ---------------------------------------------------------------- 查询面

@app.get("/counter")
def counter():
    remaining = silent_remaining()
    if remaining > 0:
        # 模拟设备不应答：挂起连接，让网管侧超时
        time.sleep(min(remaining + 5, 60))
        return jsonify({"error": "unresponsive"}), 503
    with lock:
        return jsonify({
            "counter": int(sim["counter"]),
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "traffic_bps": sim["traffic_bps"],
        })


# ---------------------------------------------------------------- 控制面

@app.post("/control/traffic")
def set_traffic():
    data = request.get_json(silent=True) or request.form
    try:
        tbps = float(data.get("traffic_bps"))
    except (TypeError, ValueError):
        return jsonify({"error": "traffic_bps 无效"}), 400
    if not 0 <= tbps <= 1e13:
        return jsonify({"error": "traffic_bps 超出范围"}), 400
    with lock:
        sim["traffic_bps"] = tbps
    return jsonify({"traffic_bps": tbps})


@app.post("/control/reboot")
def reboot():
    with lock:
        sim["counter"] = 0.0
        sim["boot_id"] = uuid.uuid4().hex[:8]
        sim["boot_mono"] = time.monotonic()
        sim["last_tick"] = time.monotonic()
        sim["silent_until"] = 0.0  # 重启后恢复应答
        sim["lpm"] = None          # 重启后低功耗演练状态丢失
    return jsonify({"boot_id": sim["boot_id"]})


@app.post("/control/silent")
def silent():
    data = request.get_json(silent=True) or request.form
    try:
        seconds = float(data.get("seconds", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "seconds 无效"}), 400
    seconds = min(max(seconds, 1), 600)
    with lock:
        sim["silent_until"] = time.monotonic() + seconds
    return jsonify({"silent_seconds": seconds})


@app.post("/control/resume")
def resume():
    with lock:
        sim["silent_until"] = 0.0
    return jsonify({"ok": True})


@app.post("/control/set_counter")
def set_counter():
    """演练辅助：直接把计数器置为指定值（用于构造接近回绕的场景）。"""
    data = request.get_json(silent=True) or request.form
    try:
        value = int(data.get("value"))
    except (TypeError, ValueError):
        return jsonify({"error": "value 无效"}), 400
    with lock:
        sim["counter"] = float(value % MODULUS)
    return jsonify({"counter": value % MODULUS})


@app.post("/control/lpm")
def lpm_on():
    """启动低功耗演练：用给定突发代替持续流量，计数器清零重新累计。

    参数（JSON）：
        idle_timeout_s: 无积压后空闲多久进入休眠（秒）
        wake_time_s:    每次唤醒耗时（秒）
        line_rate_bps:  唤醒后发送线速（bit/s）
        bursts:         [{"at": 到达偏移秒, "bytes": 字节数}]，最多 3 笔
    """
    data = request.get_json(silent=True) or {}
    try:
        idle_s = float(data.get("idle_timeout_s"))
        wake_s = float(data.get("wake_time_s"))
        line_bps = float(data.get("line_rate_bps"))
        raw_bursts = data.get("bursts") or []
        if not (0 <= idle_s <= 3600):
            raise ValueError("idle_timeout_s 超出范围")
        if not (0.05 <= wake_s <= 3600):
            raise ValueError("wake_time_s 超出范围")
        if not (1e5 <= line_bps <= 1e13):
            raise ValueError("line_rate_bps 超出范围")
        if not (0 <= len(raw_bursts) <= LpmEngine.MAX_BURSTS):
            raise ValueError("突发最多 %d 笔" % LpmEngine.MAX_BURSTS)
        bursts = []
        for b in raw_bursts:
            at = float(b["at"])
            nbytes = int(b["bytes"])
            if not (0 <= at <= 3600):
                raise ValueError("突发到达时刻超出范围")
            if not (1 <= nbytes <= 10**12):
                raise ValueError("突发字节数超出范围")
            bursts.append((at, nbytes))
    except (TypeError, ValueError, KeyError) as exc:
        return jsonify({"error": "低功耗参数无效：%s" % exc}), 400
    with lock:
        sim["lpm"] = LpmEngine(idle_s, wake_s, line_bps, bursts,
                               time.monotonic())
        sim["counter"] = 0.0  # 重新累计：此后计数器 == 已发出字节数
    return jsonify({"ok": True, "bursts": len(bursts)})


@app.post("/control/lpm/off")
def lpm_off():
    """关闭低功耗演练，恢复持续流量模式。"""
    with lock:
        sim["lpm"] = None
    return jsonify({"ok": True})


@app.get("/state")
def state():
    with lock:
        eng = sim["lpm"]
        return jsonify({
            "counter": int(sim["counter"]),
            "traffic_bps": sim["traffic_bps"],
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "silent_remaining_s": round(silent_remaining(), 1),
            "lpm": eng.view(time.monotonic()) if eng is not None else None,
        })


if __name__ == "__main__":
    threading.Thread(target=ticker, daemon=True).start()
    app.run(host="0.0.0.0", port=8001, threaded=True)
