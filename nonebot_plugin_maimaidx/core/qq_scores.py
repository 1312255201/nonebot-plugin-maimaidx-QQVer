import asyncio
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..config import log, lxnsconfig, maiconfig
from ..resources import SHANGGUMONO, pic_dir
from .clients.divingfish.client import DivingFishAPI
from .clients.divingfish.models import RecordsQueryRequest
from .clients.exceptions import MusicNotPlayError
from .clients.lxns.client import LxnsAPI
from .clients.lxns.exceptions import LXNSTokenError
from .clients.lxns.models import BaseToken, SongType
from .database.qq import User
from .image.best50 import PlayerBest50
from .image.info import song_play_data
from .image.tools import base64_to_bytesio
from .merge.models import NotPlayedResult, PlayedResult, ServiceName
from .merge.play_result import df_to_playresult, lxns_to_playresult
from .merge.player import df_to_best50, df_to_player, lxns_to_best50
from .service import mai


class ScoreInputError(ValueError):
    pass


catalog_lock = asyncio.Lock()


async def load_catalog() -> None:
    async with catalog_lock:
        if not hasattr(mai, "total_list"):
            await mai.get_music()


async def find_song_id(query: str) -> int:
    if query.isascii() and query.isdecimal():
        if 1 <= len(query) <= 9 and int(query) > 0:
            return int(query)
        raise ScoreInputError("请输入有效的曲目 ID。")
    await load_catalog()
    song = mai.total_list.by_name(query)
    if song:
        return song.song_id
    songs = mai.total_list.filter(title=query)
    if len(songs) == 1:
        return songs[0].song_id
    if songs:
        matches = "\n".join(f"{s.song_id}  {s.song_name}" for s in songs[:5])
        raise ScoreInputError(f"找到多个曲目，请用 ID 查询。\n{matches}")
    raise ScoreInputError("未找到曲目，请试试曲目 ID 或完整曲名。")


def lxns_api(user: User) -> LxnsAPI:
    if not user.access_token or not user.refresh_token:
        raise LXNSTokenError
    token = BaseToken(access_token=user.access_token, refresh_token=user.refresh_token)
    return LxnsAPI(user.qqid, token)


def record_line(record: PlayedResult) -> str:
    difficulty = record.level_label or ("绿", "黄", "红", "紫", "白", "宴")[record.level_index]
    return (
        f"{record.song_name[:32]}  {record.type} {difficulty} {record.level}"
        f"  {record.achievements:.4f}%  Ra {record.rating}"
    )


async def best_scores(user: User, username: str, *, ap: bool) -> tuple[str, list[str], bytes | None]:
    if ap and (username or user.service != ServiceName.LXNS):
        raise ScoreInputError("AP50 请先在私聊绑定落雪并切换到落雪数据源。")
    if username or user.service == ServiceName.DIVINGFISH:
        result = await DivingFishAPI(user.qqid, username or None).query_user_b50()
        player, best = df_to_player(result), df_to_best50(result)
        source = "水鱼"
    else:
        api = lxns_api(user)
        player = await api.player()
        if ap and not lxnsconfig.lxns_dev_token:
            raise ScoreInputError("落雪 AP50 需要管理员配置 LXNS_DEV_TOKEN。")
        result = await api.ap50(player.friend_code) if ap else await api.best50()
        best = lxns_to_best50(result)
        source = "落雪"
    title = f"{source} {'AP50' if ap else 'B50'} · {(player.name or '玩家')[:48]}"
    lines = [f"Rating {player.rating} | 旧版本 {best.sd_total} | 新版本 {best.dx_total}"]
    for label, scores in (("旧版本", best.sd), ("新版本", best.dx)):
        if scores:
            lines.append(label)
            lines.extend(record_line(score) for score in scores)
    if not best.sd and not best.dx:
        lines.append("暂无成绩。")
    image = None
    theme = "prism_plus" if username else user.theme.value
    if not ap and (pic_dir / theme / "b50.png").is_file():
        try:
            await asyncio.wait_for(load_catalog(), timeout=4)
        except Exception as error:
            log.warning("舞萌曲目资料暂不可用：{}", type(error).__name__)
        try:
            card = PlayerBest50(user, player=player, best50=best, is_username=bool(username))
            image = base64_to_bytesio(await card.draw()).getvalue()
        except Exception as error:
            log.opt(exception=error).warning("舞萌原版 B50 图生成失败")
    return title, lines, image


async def song_scores(user: User, query: str) -> tuple[str, list[str], bytes | None]:
    song_id = await find_song_id(query)
    if user.service == ServiceName.DIVINGFISH:
        result = await DivingFishAPI(user.qqid).query_user_records(RecordsQueryRequest(song_id=song_id))
        scores = df_to_playresult(result.records)
    else:
        if song_id >= 100000:
            original_id, song_type = song_id, SongType.UTAGE
        elif song_id >= 10000:
            original_id, song_type = song_id - 10000, SongType.DX
        else:
            original_id, song_type = song_id, SongType.STANDARD
        scores = lxns_to_playresult(await lxns_api(user).song_bests(original_id, song_type))
    if not scores:
        raise MusicNotPlayError
    title = f"单曲成绩 · {scores[0].song_name[:36]}"
    lines = [record_line(score) for score in sorted(scores, key=lambda score: score.level_index)]
    image = None
    if (pic_dir / user.theme.value / "play_info.png").is_file():
        try:
            await asyncio.wait_for(load_catalog(), timeout=4)
            if song := mai.total_list.by_id(song_id):
                played = {score.level_index: score for score in scores}
                results = [
                    played[diff.level_index] if diff.level_index in played else NotPlayedResult(
                        song_id=song_id, level_index=diff.level_index, level_value=diff.level_value,
                    )
                    for diff in song.difficulties
                ]
                encoded = await asyncio.to_thread(
                    song_play_data, user.service, user.theme, song=song, play_result=results,
                )
                image = base64_to_bytesio(encoded).getvalue()
        except Exception as error:
            log.warning("舞萌原版单曲图生成失败：{}", type(error).__name__)
    return title, lines, image


def render_score_list(title: str, lines: list[str]) -> bytes:
    font_paths = (
        maiconfig.maimaidx_font_path,
        SHANGGUMONO,
        Path("assets/scp_bot/SmileySans-Oblique.ttf"),
        Path("assets/scp_bot/msyh.ttc"),
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
    )
    for path in font_paths:
        if path is None or not path.is_file():
            continue
        try:
            font = ImageFont.truetype(str(path), 27)
            title_font = ImageFont.truetype(str(path), 36)
            break
        except OSError:
            continue
    else:
        raise OSError("未找到中文字体")
    image = Image.new("RGB", (1280, 105 + 39 * len(lines)), "#171e2c")
    draw = ImageDraw.Draw(image)
    draw.text((32, 23), title, font=title_font, fill="#89def3")
    for index, line in enumerate(lines):
        draw.text((32, 84 + index * 39), line[:95], font=font, fill="#f1f5f9")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def prepare_upload(image: bytes) -> tuple[bytes, str]:
    if len(image) <= 3 * 1024 * 1024:
        return image, "maimai-score.png"
    with Image.open(BytesIO(image)) as source:
        compressed = source.convert("RGB")
        compressed.thumbnail((1600, 2500))
        out = BytesIO()
        compressed.save(out, format="JPEG", quality=87, optimize=True)
        return out.getvalue(), "maimai-score.jpg"
