"""上联口低功耗演练引擎（纯逻辑，时钟由调用方注入，便于单测）。

状态机：

    active ──空闲计时满──> sleeping ──有突发到达──> waking ──唤醒耗时满──> active

规则（对应演练需求）：

- 突发按计划时刻到达（相对启用时刻的偏移秒），代替持续流量；
- 已到达而未发完的字节即"积压"；发送队列清空（无积压）后才开始累计空闲，
  尚有未到达的计划突发不影响空闲计时；
- 休眠期间第一笔突发到达即开始唤醒（实现选择"立即唤醒"，满足
  "第一笔到达后 1 秒内开始唤醒"的时限）；
- 等待与唤醒期间到达的突发共用同一次唤醒（唤醒结束时刻不因此改变）；
- 唤醒完成后按到达顺序（FIFO）以设定线速发送；
- tick() 返回本次发出的字节数，只有发出的字节才进 32 位计数器。
"""


class LpmEngine:
    ACTIVE = "active"        # 端口工作（发送中或空闲计时中）
    SLEEPING = "sleeping"    # 端口休眠
    WAKING = "waking"        # 唤醒中（耗时 wake_time_s，期间不能发送）

    MAX_BURSTS = 3
    WAKE_START_DEADLINE_S = 1.0  # 休眠中第一笔到达后，开始唤醒的最迟时限

    def __init__(self, idle_timeout_s, wake_time_s, line_rate_bps, bursts, t0):
        """bursts: [(到达偏移秒, 字节数), ...]，最多 MAX_BURSTS 笔。"""
        self.idle_timeout_s = float(idle_timeout_s)
        self.wake_time_s = float(wake_time_s)
        self.line_rate_bps = float(line_rate_bps)
        self.t0 = float(t0)
        self.state = self.ACTIVE
        self.idle_elapsed = 0.0        # 当前空闲已连续计时
        self.sleep_total = 0.0         # 已结算的累计休眠时长
        self.sleep_started_at = None   # 本次休眠进入时刻
        self.wake_started_at = None    # 本次唤醒开始时刻
        self.wake_end = None           # 本次唤醒完成时刻
        self.sent_total = 0.0          # 累计发出字节（= 应进计数器的量）
        self.last = float(t0)
        self.queue = []                # 已到达未发完的突发（FIFO）
        self.bursts = []               # 全部突发记录（含未到达/已发完）
        for i, (offset_s, nbytes) in enumerate(sorted(bursts), start=1):
            self.bursts.append({
                "i": i,
                "plan_at": self.t0 + float(offset_s),  # 计划到达（绝对时刻）
                "bytes": int(nbytes),
                "remaining": float(int(nbytes)),
                "state": "pending",    # pending/queued/sending/done
                "arrived_at": None,
                "start_send_at": None,
                "done_at": None,
            })
        self.pending = list(self.bursts)  # 未到达，按 plan_at 升序

    def tick(self, now):
        """把引擎推进到时刻 now，返回本次推进发出的字节数。"""
        dt = now - self.last
        self.last = now
        sent = 0.0

        # 1) 到点的计划突发入队（休眠/唤醒中到达的同样入队排队）
        while self.pending and self.pending[0]["plan_at"] <= now:
            b = self.pending.pop(0)
            b["arrived_at"] = now
            b["state"] = "queued"
            self.queue.append(b)

        # 2) 休眠中来了流量：立即开始唤醒（延迟 0，远小于 1 秒时限）；
        #    等待与唤醒期间到达的突发只是排在队列里，共用这次唤醒
        if self.state == self.SLEEPING and self.queue:
            self.sleep_total += now - self.sleep_started_at
            self.sleep_started_at = None
            self.state = self.WAKING
            self.wake_started_at = now
            self.wake_end = now + self.wake_time_s

        # 3) 唤醒耗时满，端口转为活跃
        if self.state == self.WAKING and now >= self.wake_end:
            self.state = self.ACTIVE

        # 4) 活跃：有积压按线速 FIFO 发送；无积压才累计空闲
        if self.state == self.ACTIVE:
            if self.queue:
                budget = self.line_rate_bps / 8.0 * dt
                while self.queue and budget > 0:
                    head = self.queue[0]
                    if head["start_send_at"] is None:
                        head["start_send_at"] = now
                        head["state"] = "sending"
                    take = min(head["remaining"], budget)
                    head["remaining"] -= take
                    budget -= take
                    sent += take
                    if head["remaining"] <= 1e-9:
                        head["remaining"] = 0.0
                        head["state"] = "done"
                        head["done_at"] = now
                        self.queue.pop(0)
            else:
                self.idle_elapsed += dt
                if self.idle_elapsed >= self.idle_timeout_s:
                    self.state = self.SLEEPING
                    self.sleep_started_at = now
                    self.idle_elapsed = 0.0
        self.sent_total += sent
        return sent

    def sleep_total_at(self, now):
        """累计休眠时长（含正在进行的本次休眠）。"""
        total = self.sleep_total
        if self.state == self.SLEEPING:
            total += now - self.sleep_started_at
        return total

    def view(self, now):
        """序列化当前状态（时刻换算为相对启用时的秒数，供页面/接口展示）。"""
        def rel(t):
            return round(t - self.t0, 2) if t is not None else None

        bursts = []
        for b in self.bursts:
            wait = None
            if b["arrived_at"] is not None and b["start_send_at"] is not None:
                wait = round(b["start_send_at"] - b["arrived_at"], 2)
            bursts.append({
                "i": b["i"],
                "plan_at_s": rel(b["plan_at"]),
                "arrived_at_s": rel(b["arrived_at"]),
                "bytes": b["bytes"],
                "remaining_bytes": int(b["remaining"] + 0.5),
                "state": b["state"],
                "start_send_at_s": rel(b["start_send_at"]),
                "done_at_s": rel(b["done_at"]),
                "wait_s": wait,  # 从到达到开始发送的等待
            })
        return {
            "state": self.state,
            "idle_timeout_s": self.idle_timeout_s,
            "wake_time_s": self.wake_time_s,
            "line_rate_bps": self.line_rate_bps,
            "elapsed_s": round(now - self.t0, 2),
            "idle_elapsed_s": round(self.idle_elapsed, 2),
            "sleep_total_s": round(self.sleep_total_at(now), 2),
            "wake_started_at_s": rel(self.wake_started_at),
            "wake_remaining_s": (round(max(0.0, self.wake_end - now), 2)
                                 if self.state == self.WAKING else 0.0),
            "backlog_bytes": sum(int(b["remaining"] + 0.5) for b in self.queue),
            "sent_bytes_total": int(self.sent_total + 0.5),
            "bursts": bursts,
        }
