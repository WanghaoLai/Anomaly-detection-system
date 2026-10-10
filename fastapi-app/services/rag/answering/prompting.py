"""查询转换、上下文构建与生成请求编排。"""

from __future__ import annotations

import re


class HistoryAwareQueryTransformer:
    _FOLLOW_UP_RE = re.compile(
        r"(?:这个|那个|它|它们|上述|上面|前面|刚才|该问题|该参数|该方法|其|"
        r"然后呢|怎么办|呢[？?]?$)",
        re.IGNORECASE,
    )

    def __init__(self, history_turns: int):
        self.history_turns = history_turns

    def transform(self, user_message: str, history: list) -> str:
        current = (user_message or "").strip()
        if not current or not history or self.history_turns <= 0:
            return current
        if len(current) > 16 and not self._FOLLOW_UP_RE.search(current):
            return current
        previous = [
            str(message.get("content") or "").strip()
            for message in history
            if message.get("role") == "user" and str(message.get("content") or "").strip()
        ][-self.history_turns:]
        if not previous:
            return current
        return "历史问题：" + "；".join(item[:300] for item in previous) + f"\n当前问题：{current}"
