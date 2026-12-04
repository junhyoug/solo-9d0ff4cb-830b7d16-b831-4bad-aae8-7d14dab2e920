"""低功耗演练引擎（switch/lpm.py）单元测试：注入时钟推进，无需真实等待。

覆盖：空闲超时休眠、休眠中到达立即唤醒（1 秒时限）、唤醒期间到达共用
唤醒、FIFO 发送、只有发出的字节进计数、累计休眠时间、无积压才计空闲。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "switch"))

from lpm import LpmEngine

TICK = 0.05  # 与 switch_sim.TICK_S 一致的推进粒度


class Clock:
    def __init__(self, t0=1000.0):
        self.t = t0

    def step(self, dt=TICK):
        self.t += dt
        return self.t


def run_until(engine, clock, cond, limit_s=60):
    """按 tick 推进引擎直到 cond 满足或超时，返回推进后的时刻。"""
    steps = int(limit_s / TICK)
    for _ in range(steps):
        now = clock.step()
        engine.tick(now)
        if cond():
            return now
    raise AssertionError("条件在 %.0f 秒内未满足" % limit_s)


class TestIdleSleep(unittest.TestCase):
    def test_sleep_after_idle_timeout(self):
        clk = Clock()
        eng = LpmEngine(1.5, 3.0, 1e9, [], clk.t)
        self.assertEqual(eng.state, LpmEngine.ACTIVE)
        run_until(eng, clk, lambda: eng.state == LpmEngine.SLEEPING)
        # 空闲 1.5s 后进入休眠（tick 粒度容差）
        self.assertAlmostEqual(clk.t - eng.t0, 1.5, delta=2 * TICK)
        self.assertGreaterEqual(eng.sleep_total_at(clk.t), 0.0)

    def test_no_backlog_no_bursts_sleeps_immediately_when_idle_zero(self):
        clk = Clock()
        eng = LpmEngine(0.0, 1.0, 1e9, [], clk.t)
        eng.tick(clk.step())
        self.assertEqual(eng.state, LpmEngine.SLEEPING)

    def test_pending_burst_does_not_block_idle_counting(self):
        # 计划突发尚未到达也算"无积压"：空闲计时照常，可先于突发休眠
        clk = Clock()
        eng = LpmEngine(1.0, 2.0, 1e9, [(5.0, 1000)], clk.t)
        run_until(eng, clk, lambda: eng.state == LpmEngine.SLEEPING)
        self.assertLess(clk.t - eng.t0, 5.0)  # 突发到达前已休眠


class TestWakeSharedByBursts(unittest.TestCase):
    """核心场景：两笔突发先后落在休眠期间和唤醒期间。"""

    def setUp(self):
        self.clk = Clock()
        # 空闲 1.5s 休眠；唤醒耗时 3s；线速 1Gbps
        self.eng = LpmEngine(1.5, 3.0, 1e9,
                             [(2.5, 500_000), (3.5, 300_000)], self.clk.t)

    def test_full_scenario(self):
        eng, clk = self.eng, self.clk
        rel = lambda: clk.t - eng.t0

        # 1) 空闲超时进入休眠
        run_until(eng, clk, lambda: eng.state == LpmEngine.SLEEPING)
        t_sleep = rel()
        self.assertAlmostEqual(t_sleep, 1.5, delta=2 * TICK)

        # 2) 突发1 在休眠期间到达 -> 立即开始唤醒（1 秒时限内）
        run_until(eng, clk, lambda: eng.state == LpmEngine.WAKING)
        b1 = eng.bursts[0]
        self.assertIsNotNone(b1["arrived_at"])
        wake_delay = eng.wake_started_at - b1["arrived_at"]
        self.assertLessEqual(wake_delay, LpmEngine.WAKE_START_DEADLINE_S)
        self.assertAlmostEqual(wake_delay, 0.0, delta=TICK)  # 立即唤醒
        wake_end = eng.wake_end

        # 3) 突发2 在唤醒期间到达 -> 共用这次唤醒，唤醒结束时刻不变
        run_until(eng, clk, lambda: eng.bursts[1]["arrived_at"] is not None)
        self.assertEqual(eng.state, LpmEngine.WAKING)
        self.assertEqual(eng.wake_end, wake_end)

        # 4) 唤醒完成后两笔按序发完；等待时间 ≈ 唤醒剩余
        run_until(eng, clk,
                  lambda: all(b["state"] == "done" for b in eng.bursts))
        self.assertEqual(eng.state, LpmEngine.ACTIVE)
        b1, b2 = eng.bursts
        self.assertLessEqual(b1["start_send_at"], b2["start_send_at"])  # FIFO
        wait1 = b1["start_send_at"] - b1["arrived_at"]
        wait2 = b2["start_send_at"] - b2["arrived_at"]
        self.assertAlmostEqual(wait1, 3.0, delta=3 * TICK)
        self.assertAlmostEqual(wait2, 2.0, delta=3 * TICK)

        # 5) 只有发出的字节进计数：累计发出 == 两笔之和
        self.assertEqual(int(eng.sent_total), 500_000 + 300_000)

        # 6) 发完无积压 -> 重新计空闲 -> 再次休眠；累计休眠含第一段
        run_until(eng, clk, lambda: eng.state == LpmEngine.SLEEPING)
        sleep_total = eng.sleep_total_at(clk.t)
        self.assertGreaterEqual(sleep_total, 1.0 - 2 * TICK)  # 1.5s→2.5s 一段

    def test_wake_end_not_extended_by_late_arrivals(self):
        eng, clk = self.eng, self.clk
        run_until(eng, clk, lambda: eng.state == LpmEngine.WAKING)
        wake_end = eng.wake_end
        run_until(eng, clk, lambda: eng.bursts[1]["arrived_at"] is not None)
        self.assertEqual(eng.wake_end, wake_end)
        # 唤醒完成时刻 = 第一笔到达时刻 + 唤醒耗时
        self.assertAlmostEqual(wake_end - eng.bursts[0]["arrived_at"], 3.0,
                               delta=TICK)


class TestFifoAndCounting(unittest.TestCase):
    def test_fifo_order_and_counter_bytes(self):
        clk = Clock()
        # 慢线速 100Mbps（12.5MB/s），让两笔跨多个 tick 以验证发送顺序
        eng = LpmEngine(0.5, 1.0, 1e8,
                        [(1.0, 1_000_000), (1.2, 300_000)], clk.t)
        run_until(eng, clk, lambda: all(b["state"] == "done"
                                        for b in eng.bursts), limit_s=30)
        b1, b2 = eng.bursts
        # 严格 FIFO：第一笔发完，第二笔才开始
        self.assertLessEqual(b1["done_at"], b2["start_send_at"])
        # 累计发出 == 各笔之和（只有发出的字节才进计数器）
        self.assertEqual(int(eng.sent_total), 1_300_000)
        # 发送期间不计空闲：发完前 idle_elapsed 一直为 0
        self.assertEqual(eng.idle_elapsed, 0.0)

    def test_bytes_sent_gradually_at_line_rate(self):
        clk = Clock()
        eng = LpmEngine(100.0, 0.0, 1e8, [(0.0, 1_250_000)], clk.t)  # 12.5MB/s
        # 每个 tick(0.05s) 发 625KB；第一 tick 后仍未发完
        sent = eng.tick(clk.step())
        self.assertAlmostEqual(sent, 625_000, delta=1)
        self.assertEqual(eng.bursts[0]["state"], "sending")
        run_until(eng, clk, lambda: eng.bursts[0]["state"] == "done")
        self.assertEqual(int(eng.sent_total), 1_250_000)


class TestView(unittest.TestCase):
    def test_view_fields_and_relative_times(self):
        clk = Clock()
        eng = LpmEngine(1.0, 2.0, 1e9, [(3.0, 1000)], clk.t)
        run_until(eng, clk, lambda: eng.state == LpmEngine.SLEEPING)
        v = eng.view(clk.t)
        self.assertEqual(v["state"], "sleeping")
        self.assertGreaterEqual(v["sleep_total_s"], 0.0)
        self.assertEqual(v["bursts"][0]["plan_at_s"], 3.0)
        self.assertIsNone(v["bursts"][0]["wait_s"])
        run_until(eng, clk, lambda: eng.bursts[0]["state"] == "done")
        v = eng.view(clk.t)
        b = v["bursts"][0]
        self.assertEqual(b["state"], "done")
        self.assertIsNotNone(b["wait_s"])
        self.assertEqual(v["sent_bytes_total"], 1000)


if __name__ == "__main__":
    unittest.main()
