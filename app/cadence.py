"""AI陪玩自适应频率：游戏里巡视和闲时看一眼共用同一条节奏，随「摄像头里有没有看到用户」调整。

- 看到人 → 间隔 ÷2（加快），最快 min_gap（默认 60 秒 = 1 分钟一次）
- 没看到 → 间隔 ×2（放慢），最慢 max_gap（默认 43200 秒 = 12 小时一次）
- 「第一次」变化直接调到 pivot（默认 1200 秒 = 20 分钟一次）：刚从没看到变成看到、
  刚从看到变成没看到、或刚开机第一次判断，都先回到 pivot，之后再按 ×2/÷2 走
- 用户主动说话（打字/框选看图）= 看到人：同 observe(True)，也记为「看到」
- 间隔始终夹在 [min_gap, max_gap]，每轮观察只走 2 的幂步伐
纯计算不碰 I/O，main 每轮巡视后喂结果，selftest 直接测。
"""
from __future__ import annotations


class AdaptiveCadence:
    def __init__(self, start: float = 1200, min_gap: float = 60, max_gap: float = 43200,
                 pivot: float = 1200):
        self.min_gap = float(min_gap)
        self.max_gap = max(float(max_gap), self.min_gap)
        self.pivot = self._clamp(float(pivot))
        self.gap = self._clamp(float(start))
        self.last_seen: bool | None = None  # 上一轮看没看到人；None = 还没判断过

    def _clamp(self, gap: float) -> float:
        return max(self.min_gap, min(self.max_gap, gap))

    def observe(self, seen: bool | None) -> float:
        """喂一轮结果：True 看到人 / False 没看到 / None 没判断（没拍到照片或标签不确定，间隔不变）。

        返回新间隔（秒）。
        """
        if seen is True:
            self.gap = self._clamp(self.pivot if self.last_seen is not True else self.gap / 2)
        elif seen is False:
            self.gap = self._clamp(self.pivot if self.last_seen is not False else self.gap * 2)
        if seen is not None:
            self.last_seen = seen
        return self.gap

    def user_spoke(self) -> float:
        """用户主动说话 = 看到人（第一次回到 pivot，之后 ÷2），并记为「看到」。返回新间隔。"""
        return self.observe(True)
