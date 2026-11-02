"""AI陪玩自适应频率：游戏内巡视的间隔随「摄像头里有没有看到用户」和「用户有没有主动说话」调整。

- 看到人 → 间隔 ÷ recover（加快）；没看到 → 间隔 × backoff（按倍数逐渐放慢）
- 「第一次」影响更大：刚从没看到变成看到（或刚开始就看到）÷ recover_first，
  刚从看到变成没看到（或刚开始就没看到）× backoff_first
- 用户主动说话（打字/框选看图）→ 按「第一次看到人」大幅加快
- 间隔夹在 [min_gap, max_gap]；min_gap 默认 60 秒 = 最高频率 1 分钟一次
纯计算不碰 I/O，main 每轮巡视后喂结果，selftest 直接测。
"""
from __future__ import annotations


class AdaptiveCadence:
    def __init__(self, start: float, min_gap: float = 60, max_gap: float = 600,
                 backoff: float = 1.5, backoff_first: float = 2.0,
                 recover: float = 1.3, recover_first: float = 4.0):
        self.min_gap = float(min_gap)
        self.max_gap = max(float(max_gap), self.min_gap)
        self.backoff = float(backoff)
        self.backoff_first = float(backoff_first)
        self.recover = float(recover)
        self.recover_first = float(recover_first)
        self.gap = self._clamp(float(start))
        self.last_seen: bool | None = None  # 上一轮看没看到人；None = 还没判断过

    def _clamp(self, gap: float) -> float:
        return max(self.min_gap, min(self.max_gap, gap))

    def observe(self, seen: bool | None) -> float:
        """喂一轮巡视结果：True 看到人 / False 没看到 / None 没判断（没拍到照片，间隔不变）。返回新间隔。"""
        if seen is True:
            first = self.last_seen is not True
            self.gap = self._clamp(self.gap / (self.recover_first if first else self.recover))
        elif seen is False:
            first = self.last_seen is not False
            self.gap = self._clamp(self.gap * (self.backoff_first if first else self.backoff))
        if seen is not None:
            self.last_seen = seen
        return self.gap

    def user_spoke(self) -> float:
        """用户主动说话：大幅加快（同第一次看到人），不改「看没看到」的记录。返回新间隔。"""
        self.gap = self._clamp(self.gap / self.recover_first)
        return self.gap
