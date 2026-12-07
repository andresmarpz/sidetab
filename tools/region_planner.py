"""Reference implementation of the lossless-region planner (docs/specs/01-lossless-regions.md §4.4).

The Swift engine (RegionPlanner.swift) and the later Windows port must reproduce every result
this module produces for docs/test-vectors/regions-v1.json. Blocks are indexed row-major on the
64 px grid: index = by * blocksX + bx. Masks are Python sets of indices; outputs are sorted lists.

Semantics, exactly:
  observe(changed, now):
      for every block: history = ((history << 1) | (1 if changed else 0)) & 0xFF
      for changed blocks: lastChangeUs = now
      sticky = changed ∩ owner == video; if stickyMin and |sticky| < stickyMin, sticky = ∅
               (those blocks are classified below as if region-owned: hot or cold)
      hotNew = (changed − sticky) ∩ popcount(history) >= hotMin          (history after the shift)
      cold   = changed − sticky − hotNew
  decide(sticky, hotNew, hotNewBytes, cold, coldBytes):
      hotIsVideo = hotNew nonempty and (hotNewBytes > videoBytesPerBlock * |hotNew|
                                         or |hotNew| > hotBlocksMax)
      video    = sticky ∪ (hotNew if hotIsVideo else ∅)
      lossless = cold ∪ (∅ if hotIsVideo else hotNew)
      losslessBytes = coldBytes + (0 if hotIsVideo else hotNewBytes)
      if lossless nonempty and losslessBytes > budgetBytes: video ∪= lossless; lossless = ∅
      if exclusive and video nonempty: video ∪= lossless; lossless = ∅   (one capture, one path)
  commit(lossless, video): owner = region for lossless, video for video
  settleDue(now): owner == video and now − lastChangeUs >= settleUs
  reset(): owner = region, history = 0, lastChangeUs = 0 for every block

videoBytesPerBlock = None means "never video by classification" (stage 1A); in Swift Int.max.
hotBlocksMax caps the tablet's cost: a hot set larger than this many blocks goes video however well
it compresses (a full-canvas animation compresses to ~30 B/block but costs the tablet a full-frame
decode and texture upload per frame). None means no cap.
exclusive: a capture never goes out on both paths. The tablet applies a REGION at its next draw
but shows video only after decode (8-13 ms, more when behind), so a REGION and a video frame cut
from the same capture would put blocks of capture N next to video of capture N-2 (a checkerboard
of two frames). With exclusive, any video in a capture takes all of its changed blocks.
stickyMin: a capture whose video-owned changed blocks are fewer than this releases them to the
normal hot/cold classification. Without it, exclusive plus sticky is a latch: one block that keeps
changing (a spinner, a caret, a clock) after a big change stays video forever (it never goes
100 ms without changing), and exclusive then takes every other change of every capture to video
with it (user flight logs 2026-12-06: ~50 video frames/s for an hour, every REGION a settle).
None keeps the old behaviour.
"""

REGION = "region"
VIDEO = "video"


class RegionPlanner:
    def __init__(self, blocks_x, blocks_y, hot_min=5, settle_us=100_000, budget_bytes=262_144,
                 video_bytes_per_block=2048, hot_blocks_max=None, exclusive=False, sticky_min=None):
        self.n = blocks_x * blocks_y
        self.hot_min = hot_min
        self.settle_us = settle_us
        self.budget_bytes = budget_bytes
        self.video_bytes_per_block = video_bytes_per_block
        self.hot_blocks_max = hot_blocks_max
        self.exclusive = exclusive
        self.sticky_min = sticky_min
        self.reset()

    def reset(self):
        self.history = [0] * self.n
        self.owner = [REGION] * self.n
        self.last_change = [0] * self.n

    def observe(self, changed, now_us):
        changed = set(changed)
        for i in range(self.n):
            self.history[i] = ((self.history[i] << 1) | (1 if i in changed else 0)) & 0xFF
        for i in changed:
            self.last_change[i] = now_us
        sticky = {i for i in changed if self.owner[i] == VIDEO}
        if self.sticky_min is not None and len(sticky) < self.sticky_min:
            sticky = set()
        hot = {i for i in changed - sticky
               if bin(self.history[i]).count("1") >= self.hot_min}
        cold = changed - sticky - hot
        return sticky, hot, cold

    def decide(self, sticky, hot, hot_bytes, cold, cold_bytes):
        vbb = self.video_bytes_per_block
        hmax = self.hot_blocks_max
        hot_is_video = bool(hot) and ((vbb is not None and hot_bytes > vbb * len(hot))
                                      or (hmax is not None and len(hot) > hmax))
        video = set(sticky) | (set(hot) if hot_is_video else set())
        lossless = set(cold) | (set() if hot_is_video else set(hot))
        lossless_bytes = cold_bytes + (0 if hot_is_video else hot_bytes)
        if lossless and lossless_bytes > self.budget_bytes:
            video |= lossless
            lossless = set()
        if self.exclusive and video and lossless:
            video |= lossless
            lossless = set()
        return lossless, video

    def commit(self, lossless, video):
        for i in lossless:
            self.owner[i] = REGION
        for i in video:
            self.owner[i] = VIDEO

    def settle_due(self, now_us):
        return {i for i in range(self.n)
                if self.owner[i] == VIDEO and now_us - self.last_change[i] >= self.settle_us}
