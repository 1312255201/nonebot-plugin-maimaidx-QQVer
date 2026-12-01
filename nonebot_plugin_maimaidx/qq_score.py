import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from httpx import HTTPError as NetworkError
from nonebot import on_message
from nonebot.adapters.qq import Bot, MessageSegment
from nonebot.adapters.qq.event import C2CMessageCreateEvent, GroupAtMessageCreateEvent
from nonebot.adapters.qq.exception import QQAdapterException
from nonebot.exception import ActionFailed
from nonebot.rule import to_me
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from .config import dfconfig, log, lxnsconfig
from .core.clients.divingfish.exceptions import (
    DivingFishBindingMismatchError,
    DivingFishConfirmationCodeError,
    DivingFishNotAuthorizedError,
    DivingFishOAuthError,
    DivingFishRecordsAccessDeniedError,
    DivingFishUserDisabledQueryError,
    DivingFishUserNotFoundError,
)
from .core.clients.divingfish.oauth import (
    DivingFishOAuth,
    binding_label,
    get_access_token,
    token_subject,
)
from .core.clients.exceptions import HTTPError, MusicNotPlayError, UnknownError, UserNotBindError, UserNotExistsError
from .core.clients.lxns.client import LxnsAPI, OAuth2
from .core.clients.lxns.exceptions import LXNSOAuthError, LXNSTokenError
from .core.database.qq import User, get_user, update_user
from .core.merge.models import ServiceName
from .core.oauth.divingfish_oauth import extract_confirmation_code
from .core.oauth.lxns_oauth import extract_authorization_code
from .core.qq_scores import ScoreInputError, best_scores, prepare_upload, render_score_list, song_scores


QQEvent = C2CMessageCreateEvent | GroupAtMessageCreateEvent
ALIASES = {
    "b50": "b50", "ap50": "ap50", "info": "info", "minfo": "info",
    "dfbind": "dfbind", "绑定水鱼": "dfbind", "绑定df": "dfbind",
    "lxbind": "lxbind", "绑定落雪": "lxbind", "绑定lx": "lxbind",
    "数据源": "source", "帮助maimaidx": "help", "舞萌帮助": "help",
}
HELP = """舞萌 DX 查分
b50：查自己的 B50
b50 用户名：按水鱼查分器用户名查询已公开的 B50
info 曲目ID或曲名：查自己的单曲成绩
ap50：查落雪 AP50
dfbind：绑定水鱼查分器
lxbind：在私聊绑定落雪查分器
数据源 0 / 1：切换水鱼 / 落雪
群聊请先 @机器人，指令可加 /"""

# 只在当前会话接收绑定凭据。重启后重新发起授权。
pending: dict[tuple[str, str], tuple[str, str, str, float]] = {}
locks = [asyncio.Lock() for _ in range(64)]


def identity(bot: Bot, event: QQEvent) -> str:
    scene = "c2c" if isinstance(event, C2CMessageCreateEvent) else "group"
    return f"qq:{bot.self_id}:{scene}:{event.get_user_id()}"


def parse_command(text: str) -> tuple[str, str] | None:
    parts = text.strip().removeprefix("/").split(None, 1)
    name = ALIASES.get(parts[0].casefold()) if parts else None
    if name:
        return name, parts[1].strip() if len(parts) == 2 else ""
    return None


def binding_key(bot: Bot, event: QQEvent) -> tuple[str, str]:
    return identity(bot, event), getattr(event, "group_openid", "")


def event_command(bot: Bot, event: QQEvent) -> tuple[str, str] | None:
    text = event.get_plaintext()
    if parsed := parse_command(text):
        return parsed
    session = pending.get(binding_key(bot, event))
    if session and session[0] == "df" and session[3] > monotonic():
        if code := extract_confirmation_code(text):
            return "dfbind", code
    return None


async def is_score_command(bot: Bot, event: QQEvent) -> bool:
    return event_command(bot, event) is not None


match_score = on_message(rule=to_me() & is_score_command, priority=8, block=True)


def remember(key: tuple[str, str], service: str, ttl: int, *, state: str = "", verifier: str = "") -> None:
    now = monotonic()
    for expired in [k for k, value in pending.items() if value[3] <= now]:
        del pending[expired]
    pending[key] = service, state, verifier, now + ttl


def binding_state(key: tuple[str, str], service: str) -> tuple[str, str]:
    session = pending.get(key)
    if session is None or session[3] <= monotonic() or session[0] != service:
        command = "dfbind" if service == "df" else "lxbind"
        raise ScoreInputError(f"这次授权已过期，或链接在别的群或私聊发起。请在这里单独发 {command} 获取新链接。")
    return session[1], session[2]


async def bind_fish(user: User, key: tuple[str, str], arg: str) -> str:
    if not dfconfig.oauth_enabled:
        raise ScoreInputError("暂未配置水鱼 OAuth。公开成绩可以发送 b50 水鱼用户名 查询。")
    if not arg:
        authorization = await DivingFishOAuth().device_authorization(user.qqid)
        remember(key, "df", 20 * 60)
        return (
            f"打开水鱼授权链接，核对绑定标识 {binding_label(user.qqid)} 后确认授权。\n"
            f"{authorization.verification_uri_complete}\n"
            "授权页显示确认码后，请在这里直接发确认码，也可以发 dfbind 确认码。\n"
            "群里发送时记得 @机器人。请勿把授权链接或确认码发给其他人。"
        )
    binding_state(key, "df")
    code = extract_confirmation_code(arg)
    if code is None:
        raise ScoreInputError("确认码格式不正确。请发送 dfbind 确认码。")
    redeemed = await DivingFishOAuth().redeem(user.qqid, code)
    try:
        access = await get_access_token(user.qqid, refresh=True)
    except DivingFishNotAuthorizedError as error:
        raise DivingFishBindingMismatchError from error
    if redeemed.sub and token_subject(access) != redeemed.sub:
        raise DivingFishBindingMismatchError
    await update_user(user.qqid, service=ServiceName.DIVINGFISH)
    pending.pop(key, None)
    return "水鱼绑定成功，已切换到水鱼数据源。"


async def bind_lxns(user: User, key: tuple[str, str], arg: str) -> str:
    if not (lxnsconfig.lx_client_id and lxnsconfig.lx_client_secret and lxnsconfig.redirect_uri):
        raise ScoreInputError("暂未配置落雪 OAuth。")
    callback = urlsplit(lxnsconfig.redirect_uri)
    if not arg:
        state = token_urlsafe(24)
        verifier = token_urlsafe(48)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = urlencode({
            "response_type": "code", "client_id": lxnsconfig.lx_client_id,
            "redirect_uri": lxnsconfig.redirect_uri, "scope": "read_player",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        remember(key, "lx", 600, state=state, verifier=verifier)
        return ("请打开落雪授权链接。完成后在本私聊发送 lxbind 完整回调链接。\n"
                f"https://maimai.lxns.net/oauth/authorize?{query}")
    state, verifier = binding_state(key, "lx")
    supplied = urlsplit(arg)
    params = parse_qs(supplied.query)
    returned_state = params.get("state", [""])[0]
    if (supplied.scheme, supplied.netloc, supplied.path) != (callback.scheme, callback.netloc, callback.path) or (
        not returned_state.isascii() or not compare_digest(returned_state, state)
    ):
        raise ScoreInputError("请发送本次授权完成后的完整回调链接。")
    codes = params.get("code", [])
    code = extract_authorization_code(codes[0]) if len(codes) == 1 else None
    if not code:
        raise ScoreInputError("回调链接里没有有效的落雪授权码。")
    token = await OAuth2().fetch_token(code, code_verifier=verifier)
    player = await LxnsAPI(user.qqid, token).player()
    await update_user(user.qqid, service=ServiceName.LXNS, friend_code=player.friend_code, token=token)
    pending.pop(key, None)
    return "落雪绑定成功，已切换到落雪数据源。"


async def send_score(bot: Bot, event: QQEvent, title: str, lines: list[str], image: bytes | None) -> None:
    try:
        if image is None:
            image = await asyncio.to_thread(render_score_list, title, lines)
        image, filename = await asyncio.to_thread(prepare_upload, image)
    except OSError as error:
        log.warning("舞萌成绩图生成失败：{}", error)
        reason = "成绩图生成失败"
    else:
        try:
            await bot.send(event, MessageSegment.file_image(image, file_name=filename))
            return
        except QQAdapterException as error:
            code = getattr(error, "code", None)
            log.warning("舞萌 QQ 图片发送失败：{}，状态 {}，错误码 {}",
                        type(error).__name__, getattr(error, "status_code", None), code)
            reason = f"QQ 图片发送失败（{code}）" if code else "QQ 图片发送失败"
    summary = "\n".join([title, *lines[:7]])[:1100]
    await bot.send(event, summary + f"\n{reason}，已改发文字。")


@match_score.handle()
async def handle_score(bot: Bot, event: QQEvent):
    parsed = event_command(bot, event)
    if parsed is None:
        return
    command, arg = parsed
    if command == "help":
        await bot.send(event, HELP)
        return
    if len(arg) > (2048 if command == "lxbind" else 120):
        await bot.send(event, "参数过长，请检查指令格式。")
        return
    private = isinstance(event, C2CMessageCreateEvent)
    if command == "lxbind" and not private:
        await bot.send(event, "请在与机器人的单聊中发送 lxbind，授权完成后也在单聊查落雪成绩。")
        return
    key = binding_key(bot, event)
    user_id = key[0]
    try:
        async with locks[hash(user_id) % len(locks)]:
            try:
                user = await get_user(user_id)
            except UserNotBindError:
                user = User(qqid=user_id)
            if command in {"b50", "ap50"}:
                await send_score(bot, event, *await best_scores(user, arg, ap=command == "ap50"))
                return
            if command == "info":
                if not arg:
                    raise ScoreInputError("用法：info 曲目ID或曲名")
                await send_score(bot, event, *await song_scores(user, arg))
                return
            elif command == "dfbind":
                reply = await bind_fish(user, key, arg)
            elif command == "lxbind":
                reply = await bind_lxns(user, key, arg)
            else:
                source = ServiceName.get_by_index(arg)
                if source is None:
                    raise ScoreInputError("发送 数据源 0 切换水鱼，数据源 1 切换落雪。")
                if source == ServiceName.LXNS and not user.refresh_token:
                    raise ScoreInputError("请先在单聊发送 lxbind 完成落雪授权。")
                await update_user(user_id, service=source)
                reply = "已切换到水鱼。" if source == ServiceName.DIVINGFISH else "已切换到落雪。"
    except ScoreInputError as error:
        reply = str(error)
    except DivingFishBindingMismatchError:
        reply = "确认码不属于当前身份，请重新发起水鱼绑定。"
    except DivingFishConfirmationCodeError:
        reply = "确认码无效或已过期，请重新发送 dfbind 获取链接。"
    except DivingFishNotAuthorizedError:
        if not dfconfig.oauth_enabled:
            reply = "机器人还没有配置水鱼 OAuth。可以用 b50 水鱼用户名 查询公开成绩。"
        else:
            reply = "当前 QQ 身份还没有授权水鱼。请先发 dfbind，打开链接后把确认码发回来。"
    except DivingFishRecordsAccessDeniedError:
        reply = "水鱼拒绝了成绩读取。请确认已同意水鱼查分器协议，并让管理员核对应用的成绩读取权限。"
    except DivingFishOAuthError:
        reply = "水鱼授权接口暂不可用，请稍后再试或让管理员核对水鱼 OAuth 应用配置。"
    except (LXNSOAuthError, LXNSTokenError):
        reply = "落雪授权无效或已过期，请在单聊重新发送 lxbind。"
    except (DivingFishUserNotFoundError, UserNotExistsError):
        reply = "未找到用户，请核对水鱼查分器用户名。"
    except DivingFishUserDisabledQueryError:
        reply = "该用户的成绩未公开。查询自己的成绩请先完成水鱼授权。"
    except MusicNotPlayError:
        reply = "没有找到这首歌的成绩。"
    except (HTTPError, NetworkError, UnknownError, ValidationError, SQLAlchemyError, OSError, ValueError, ActionFailed) as error:
        log.warning("舞萌指令 {} 失败：{}", command, type(error).__name__)
        reply = "查分操作失败，请稍后再试。"
    await bot.send(event, reply)
