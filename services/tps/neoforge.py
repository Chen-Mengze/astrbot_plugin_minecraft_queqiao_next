"""NeoForge 的 neoforge tps 输出。

NeoForge 1.20.4 及更早沿用 Forge 的“Overall: Mean tick time: ... Mean TPS: ...”；
1.21 起改为“Overall: 20.000 TPS (6.167 ms/tick)”，完整输出会先逐维度列出
大量“<维度>: 20.000 TPS (...)”行，最后才给出 Overall 汇总行。两代格式都在
本模块解析，不依赖 Forge 模块——两个加载器的输出已经分叉，不能共用一套正则。

只解析 `Overall` 汇总行：维度行的数值代表单个维度的 TPS，不代表整服 Overall；
缺少 Overall（例如输出被截断或只查询了单个维度）时返回 None，绝不拿维度值顶替。
"""

from __future__ import annotations

import re

from .base import TpsProvider, TpsValues, normalize_command, tps_float

# 完整 `neoforge tps` 才会输出 Overall 汇总行；子命令参数（dimension）只输出
# 单个维度行、没有 Overall，因此不作为候选。旧版 NeoForge 兼容 forge tps。
COMMANDS = (
    "neoforge tps",
    "forge tps",
)

# 新版（1.21+）：Overall: 20.000 TPS (6.167 ms/tick)
_OVERALL_RE = re.compile(r"Overall\s*:[^\r\n]*?([\d.]+)\s*TPS\b", re.IGNORECASE)
# 旧版（<=1.20.4，沿用 Forge 文本）：Overall: Mean tick time: ... Mean TPS: ...
_LEGACY_OVERALL_RE = re.compile(
    r"Overall\s*:[^\r\n]*?Mean\s+TPS\s*:\s*([\d.]+)", re.IGNORECASE
)


def parse(text: str) -> TpsValues | None:
    # 只认 Overall 汇总行：新版 → 旧版
    for pattern in (_OVERALL_RE, _LEGACY_OVERALL_RE):
        matched = pattern.search(text)
        if matched is None:
            continue
        value = tps_float(matched.group(1))
        if value is not None:
            return (value, None, None)
    return None


def _brand_from_command(command: str) -> str | None:
    normalized = normalize_command(command)
    if normalized == "neoforge tps" or normalized.startswith("neoforge tps "):
        return "neoforge"
    return None


PROVIDER = TpsProvider(
    name="neoforge",
    brands=("neoforge",),
    commands=COMMANDS,
    parse=parse,
    long_commands=("neoforge tps", "forge tps"),
    brand_from_command=_brand_from_command,
)
