"""端到端实测脚本：要求演练页(8080)与样例交换机(8001)已在运行。

覆盖：基线测速、回绕唯一解、回绕歧义、增量异常、断答（漏答占额度）、
设备重启、查询限额。全部通过网页/控制面真实接口驱动。

用法: python3 tests/integration_check.py
环境变量 APP_URL / SWITCH_URL 可覆盖默认地址。
"""
import json
import os
import time
import urllib.parse
import urllib.request

APP = os.environ.get("APP_URL", "http://localhost:8080")
SW = os.environ.get("SWITCH_URL", "http://localhost:8001")
MOD = 1 << 32

failures = []


def http_json(method, url, body=None, timeout=8):
    data = headers = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def post_form(path, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(APP + path, data=data, method="POST")
    urllib.request.urlopen(req, timeout=10).read()  # 跟随 302 回首页


def app_state():
    return http_json("GET", APP + "/api/state")


def sw_state():
    return http_json("GET", SW + "/state")


def set_config(line_mbps, quota, interval, traffic_mbps=None):
    fields = {"line_rate_mbps": line_mbps, "quota_per_min": quota,
              "poll_interval_s": interval}
    if traffic_mbps is not None:
        fields["traffic_mbps"] = traffic_mbps
    post_form("/config", fields)


def check(desc, ok, detail=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", desc, detail))
    if not ok:
        failures.append(desc)


def wait_for(desc, cond, timeout_s, poll_s=0.4):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if cond():
            check(desc, True)
            return True
        time.sleep(poll_s)
    check(desc, False, "（等待 %.0fs 超时）" % timeout_s)
    return False


def rate_ok(target=300e6, tol=0.10):
    s = app_state()
    r = s["last_rate_bps"]
    return (s["last_status"] == "ok" and r is not None
            and abs(r - target) / target < tol)


def main():
    print("== 0. 等待服务就绪 ==")
    wait_for("演练页可访问", lambda: app_state()["quota_limit"] > 0, 15)
    wait_for("样例交换机可访问", lambda: sw_state()["counter"] >= 0, 15)

    print("== 1. 基线测速（线速 1G，流量 300M，间隔 0.5s） ==")
    set_config(1000, 200, 0.5, traffic_mbps=300)
    wait_for("测得速率≈300Mbps", rate_ok, 10)
    s = app_state()
    check("速率数值在 ±10% 内", s["last_rate_bps"] is not None
          and abs(s["last_rate_bps"] - 300e6) / 300e6 < 0.10,
          "rate=%s" % s["last_rate_bps"])

    print("== 2. 回绕唯一解（计数器置到 2^32 附近，跨回绕后仍应唯一） ==")
    http_json("POST", SW + "/control/set_counter", {"value": MOD - 5_000_000})
    c0 = sw_state()["counter"]
    time.sleep(2.5)
    c1 = sw_state()["counter"]
    check("计数器确实跨过 2^32", c1 < c0, "before=%d after=%d" % (c0, c1))
    check("跨回绕后仍唯一解且速率≈300Mbps", rate_ok(),
          "rate=%s status=%s" % (app_state()["last_rate_bps"],
                                 app_state()["last_status"]))

    print("== 3. 回绕歧义（线速提到 100G，间隔 2s，上限≥2^32） ==")
    set_config(100000, 200, 2)
    wait_for("状态变为回绕歧义",
             lambda: app_state()["last_status"] == "ambiguous", 10)
    check("缺值原因提及回绕", "回绕" in app_state()["last_reason"],
          app_state()["last_reason"])

    print("== 4. 增量异常（线速 100M < 流量 300M） ==")
    set_config(100, 200, 0.5)
    wait_for("状态变为增量异常",
             lambda: app_state()["last_status"] == "impossible", 10)
    set_config(1000, 200, 0.5)
    wait_for("恢复线速后测速恢复", rate_ok, 10)

    print("== 5. 断答（不应答 5s，漏答照样占额度） ==")
    total_before = app_state()["attempts_total"]
    http_json("POST", SW + "/control/silent", {"seconds": 5})
    wait_for("状态变为设备未应答",
             lambda: app_state()["last_status"] == "timeout", 8)
    time.sleep(2)
    total_during = app_state()["attempts_total"]
    check("断答期间查询次数仍在累计（漏答占额度）",
          total_during > total_before,
          "total %d -> %d" % (total_before, total_during))
    wait_for("恢复应答后测速恢复", rate_ok, 15)

    print("== 6. 设备重启（经演练页注入） ==")
    boot0 = sw_state()["boot_id"]
    post_form("/inject/reboot", {})
    wait_for("检测到设备重启", lambda: any(
        h["status"] == "reboot" for h in app_state()["history"][-8:]), 10)
    boot1 = sw_state()["boot_id"]
    check("启动标识已更换", boot0 != boot1, "%s -> %s" % (boot0, boot1))
    wait_for("重启后重新建立基线并恢复测速", rate_ok, 10)

    print("== 7. 查询限额（限额 4 次/分钟，间隔 0.5s） ==")
    set_config(1000, 4, 0.5)
    wait_for("额度耗尽后跳过轮询",
             lambda: app_state()["last_status"] == "quota", 15)
    used_a = app_state()["quota_used"]
    time.sleep(2)
    used_b = app_state()["quota_used"]
    check("跳过后已用额度不再增长（限额生效）", used_b <= used_a,
          "used %d -> %d（只减不增：旧记录滑出窗口，无新增消耗）" % (used_a, used_b))
    set_config(1000, 200, 0.5)
    wait_for("调高限额后恢复测速", rate_ok, 10)

    print("== 8. 低功耗演练：两笔突发先后落在休眠和唤醒期间 ==")
    # 空闲 1.5s 休眠、唤醒耗时 3s、线速 1Gbps；
    # 突发1 t=2.5s 到达（落在休眠期间），突发2 t=3.5s 到达（落在唤醒期间）
    post_form("/lpm/config", {
        "idle_timeout_s": 1.5, "wake_time_s": 3, "lpm_line_rate_mbps": 1000,
        "burst1_at": 2.5, "burst1_bytes": 500000,
        "burst2_at": 3.5, "burst2_bytes": 300000,
        "burst3_at": "", "burst3_bytes": "",
    })
    t0 = time.time()

    def lpm():
        return (app_state().get("switch") or {}).get("lpm") or {}

    def lpm_state():
        return lpm().get("state")

    def burst(i):
        bursts = lpm().get("bursts") or []
        return bursts[i] if len(bursts) > i else {}

    def all_done():
        bs = lpm().get("bursts") or []
        return len(bs) == 2 and all(b["state"] == "done" for b in bs)

    wait_for("无积压空闲超时后端口休眠",
             lambda: lpm_state() == "sleeping", 4, poll_s=0.15)
    t_sleep = time.time() - t0
    check("休眠发生在空闲阈值（1.5s）附近", 1.0 <= t_sleep <= 2.4,
          "t=%.2fs" % t_sleep)

    wait_for("突发1 在休眠期间到达并触发唤醒",
             lambda: lpm_state() == "waking", 4, poll_s=0.15)
    v = lpm()
    b1 = v["bursts"][0]
    check("突发1 到达后 1 秒内开始唤醒",
          b1["arrived_at_s"] is not None and v["wake_started_at_s"] is not None
          and v["wake_started_at_s"] - b1["arrived_at_s"] <= 1.0,
          "arrived=%.2fs wake_started=%.2fs"
          % (b1["arrived_at_s"], v["wake_started_at_s"]))

    wait_for("突发2 在唤醒期间到达",
             lambda: burst(1).get("arrived_at_s") is not None, 4, poll_s=0.15)
    v = lpm()
    check("突发2 到达时端口仍在唤醒中（共用本次唤醒）",
          v["state"] == "waking" and v["wake_remaining_s"] > 0,
          "state=%s wake_remaining=%.2f" % (v["state"], v["wake_remaining_s"]))

    wait_for("唤醒完成后两笔突发均发完", all_done, 6, poll_s=0.2)
    v = lpm()
    b1, b2 = v["bursts"]
    check("突发1 等待≈3s（到达→唤醒完成）",
          b1["wait_s"] is not None and abs(b1["wait_s"] - 3.0) <= 0.6,
          "wait=%s" % b1["wait_s"])
    check("突发2 等待≈2s（共用唤醒）",
          b2["wait_s"] is not None and abs(b2["wait_s"] - 2.0) <= 0.6,
          "wait=%s" % b2["wait_s"])
    check("按到达顺序发送（FIFO）",
          b1["start_send_at_s"] <= b2["start_send_at_s"],
          "#1@%s #2@%s" % (b1["start_send_at_s"], b2["start_send_at_s"]))
    counter_now = sw_state()["counter"]
    check("计数器==两笔字节之和（只有发出的字节进 32 位计数器）",
          counter_now == 800000, "counter=%d" % counter_now)
    check("端口累计休眠时间≥0.8s（第一段 1.5s→2.5s）",
          v["sleep_total_s"] >= 0.8, "sleep_total=%.2f" % v["sleep_total_s"])

    wait_for("发完无积压后再次空闲休眠",
             lambda: lpm_state() == "sleeping", 5, poll_s=0.2)
    time.sleep(1.5)  # 让第二段休眠累计一段时间
    v = lpm()
    check("累计休眠时间继续增长（第二段休眠计入）",
          v["sleep_total_s"] >= 2.0, "sleep_total=%.2f" % v["sleep_total_s"])

    print("== 9. 关闭低功耗，恢复持续流量 ==")
    post_form("/lpm/off", {})
    set_config(1000, 200, 0.5, traffic_mbps=300)
    wait_for("关闭低功耗后恢复持续流量测速", rate_ok, 10)

    print()
    if failures:
        print("共 %d 项未通过: %s" % (len(failures), failures))
        raise SystemExit(1)
    print("全部实测通过。")


if __name__ == "__main__":
    main()
