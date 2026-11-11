"""AI陪玩自适应频率：游戏里巡视和闲时看一眼共用同一条节奏，随「摄像头里有没有看到用户」调整。

- 挡位（任务栏「活跃度」弹窗）把间隔夹进挡位区间内自适应：高 = 1~5 分钟、中 = 10~40 分钟、
  低 = 1~12 小时。边界与 main._buddy_status 的配色分档对齐（≤300 high、≤2400 medium）
- 挡内看到人 → 间隔 ÷2（加快），没看到 → ×2（放慢），不出挡
- 「第一次」变化直接调到 pivot（默认 1200 秒 = 20 分钟一次）：刚从没看到变成看到、
  刚从看到变成没看到、或刚开机第一次判断，都先回到 pivot，之后再按 ×2/÷2 走
- 用户主动说话（打字/框选看图）始终将间隔减半，也记为「看到」
- 2026-11-03 定稿：全距「自动」挡已移除（原 ÷2 到 1 分钟 / ×2 到 12 小时的不限挡模式），
  挡位只在高/中/低之间切；main 用 is_first_change 判断「第一次看到/第一次没看到人」，
  此时把挡位自动切到中挡。set_band(None)（不限挡）仅作为纯计算能力保留，main 不再传入
纯计算不碰 I/O，main 每轮巡视后喂结果，selftest 直接测。
"""
from __future__ import annotations

# 挡位 → 间隔夹逼区间（秒）：高 = 1~5 分钟；中 = 10~40 分钟；低 = 1~12 小时。
# （原「自动 = None 不限」全距挡已移除，None 仅作纯计算能力保留）
ACTIVITY_BANDS: dict[str, tuple[float, float]] = {
    "high": (60, 300),
    "medium": (600, 2400),
    "low": (3600, 43200),
}


class AdaptiveCadence:
    def __init__(self, start: float = 1200, min_gap: float = 60, max_gap: float = 43200,
                 pivot: float = 1200):
        self._band: tuple[float, float] | None = None  # 挡位区间；None = 不限挡（纯计算能力保留，main 已不用）
        self.min_gap = float(min_gap)
        self.max_gap = max(float(max_gap), self.min_gap)
        self.pivot = self._clamp(float(pivot))
        self.gap = self._clamp(float(start))
        self.last_seen: bool | None = None  # 上一轮看没看到人；None = 还没判断过

    def _clamp(self, gap: float) -> float:
        lo, hi = self.min_gap, self.max_gap
        if self._band:
            # 挡位区间与配置全距求交；配置把全距缩到和挡位不相交时收敛成单点，别让 lo > hi
            lo = min(max(self._band[0], lo), hi)
            hi = max(min(self._band[1], hi), lo)
        return max(lo, min(hi, gap))

    def set_band(self, band: tuple[float, float] | None) -> None:
        """设挡位夹逼区间（秒）；None = 回自动。当前间隔立即夹进新区间。"""
        self._band = band
        self.gap = self._clamp(self.gap)

    def is_first_change(self, seen: bool | None) -> bool:
        """本轮 seen 是否是「第一次」变化：看到↔没看到翻转才算；
        开机首次判断（last_seen None，之前没结论谈不上「变」）和没判断（seen None）都不算。

        main 据此在第一次看到/第一次看到人不在时把挡位自动切到中挡（observe 之前调用）。
        """
        return seen is not None and self.last_seen is not None and self.last_seen is not seen

    def observe(self, seen: bool | None) -> float:
        """喂一轮结果：True 看到人 / False 没看到 / None 没判断（没拍到照片或标签不确定，间隔不变）。

        「第一次」变化（看到↔没看到翻转）回 pivot，挡内连续看到 ÷2、连续没看到 ×2。
        开机首次判断（last_seen None）不算变化，直接 ÷2/×2。返回新间隔（秒）。
        """
        first = self.is_first_change(seen)
        if seen is True:
            self.gap = self._clamp(self.pivot if first else self.gap / 2)
        elif seen is False:
            self.gap = self._clamp(self.pivot if first else self.gap * 2)
        if seen is not None:
            self.last_seen = seen
        return self.gap

    def observe_simple(self, seen: bool | None) -> float:
        """不判「第一次变化」、不回 pivot 的朴素调频：True ÷2 / False ×2（仍受挡位与全距夹逼）。

        闲时按键鼠活动喂（main._idle_screen_look）：人走开/回来是常态，
        不该像摄像头在场判定那样把间隔拍回 pivot。
        """
        if seen is True:
            self.gap = self._clamp(self.gap / 2)
        elif seen is False:
            self.gap = self._clamp(self.gap * 2)
        if seen is not None:
            self.last_seen = seen
        return self.gap

    def user_spoke(self) -> float:
        """User dialogue always halves the gap, including the first interaction."""
        self.gap = self._clamp(self.gap / 2)
        self.last_seen = True
        return self.gap
