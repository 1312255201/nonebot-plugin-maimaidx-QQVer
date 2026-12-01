from nonebot.plugin import PluginMetadata

from . import qq_score as qq_score
from .config import BaseConfig, dfconfig, driver
from .core.clients.divingfish.client import DivingFishAPI
from .core.database.qq import create_database, engine

__plugin_meta__ = PluginMetadata(
    name="舞萌 DX 查分 QQ 版",
    description="在 QQ 群聊和单聊查询水鱼与落雪查分器成绩",
    usage="发送「帮助maimaiDX」查看查分指令",
    type="application",
    config=BaseConfig,
    homepage="https://github.com/1312255201/nonebot-plugin-maimaidx-QQVer",
    supported_adapters={"~qq"},
)


@driver.on_startup
async def prepare_scores():
    await create_database()
    if dfconfig.divingfish_prober_proxy:
        DivingFishAPI.set_proxy()


@driver.on_shutdown
async def close_scores():
    await engine.dispose()
