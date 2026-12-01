import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import nonebot
from nonebot.adapters import Adapter
from nonebot.adapters.qq import Bot
from nonebot.adapters.qq.config import BotInfo
from nonebot.adapters.qq.event import C2CMessageCreateEvent, GroupAtMessageCreateEvent
from nonebot.message import handle_event
from PIL import Image

temp = tempfile.TemporaryDirectory()
root = Path(temp.name)
nonebot.init(
    driver="~none", _env_file=(), log_level="WARNING",
    maimaidx_path=str(root / "static"), maimaidx_qq_data_dir=str(root / "data"),
)
assert nonebot.load_plugin("nonebot_plugin_maimaidx") is not None

from nonebot_plugin_maimaidx import qq_score
from nonebot_plugin_maimaidx.core.clients.divingfish.client import DivingFishAPI
from nonebot_plugin_maimaidx.core.clients.divingfish.models import UserAllRecords, UserInfo
from nonebot_plugin_maimaidx.core.database.qq import User, create_database, engine, get_user, update_user
from nonebot_plugin_maimaidx.core.merge.models import ServiceName
from nonebot_plugin_maimaidx.core.image.best50 import PlayerBest50
from nonebot_plugin_maimaidx.core.image.tools import base64_to_bytesio
from nonebot_plugin_maimaidx.core.merge.player import df_to_best50, df_to_player
from nonebot_plugin_maimaidx.core.clients.lxns.models import Best50
from nonebot_plugin_maimaidx.core.qq_scores import best_scores


def group_event(text, user="member-openid"):
    return GroupAtMessageCreateEvent.model_validate({
        "id": "incoming", "content": text, "timestamp": "2026-12-01T12:00:00+08:00",
        "author": {"id": "legacy-id", "member_openid": user, "bot": False, "member_role": "member"},
        "group_id": "legacy-group", "group_openid": "group-openid",
    })


class OfflineAdapter(Adapter):
    @classmethod
    def get_name(cls):
        return "QQ"

    async def _call_api(self, bot, api, **data):
        raise AssertionError("Tests must not call QQ.")


class ScoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await create_database()
        qq_score.pending.clear()
        self.addAsyncCleanup(engine.dispose)
        self.bot = Bot(OfflineAdapter(nonebot.get_driver()), "1234", BotInfo(id="1234", secret="offline"))

    async def test_original_b50_draws_without_preloaded_sprites_or_catalog(self):
        score = UserInfo.model_validate({
            "username": "player", "nickname": "测试玩家", "rating": 300, "additional_rating": 0,
            "charts": {"sd": [{
                "song_id": 799, "title": "曲名", "level_index": 4, "type": "SD",
                "level": "13", "level_label": "Re:MASTER", "achievements": 100,
                "ra": 300, "rate": "sss", "ds": 13.2, "dxScore": 2050,
            }]},
        })
        sprite_paths = []

        def placeholder(path):
            sprite_paths.append(Path(path).name)
            return Image.new("RGBA", (1400, 1600) if Path(path).name == "b50.png" else (100, 100))

        with patch("PIL.Image.open", side_effect=placeholder), \
             patch("nonebot_plugin_maimaidx.core.image.base.DrawText.draw") as draw_text, \
             patch("nonebot_plugin_maimaidx.core.image.base.mai", new=SimpleNamespace()):
            user = User(qqid="qq:1234:group:score-user")
            card = PlayerBest50(user, player=df_to_player(score), best50=df_to_best50(score))
            image = base64_to_bytesio(await card.draw()).getvalue()
        self.assertIn("b50_score_remaster.png", sprite_paths)
        self.assertTrue(any(call.args[3] == "13.2 -> 300" for call in draw_text.call_args_list))
        with Image.open(BytesIO(image)) as result:
            self.assertEqual(result.size, (1400, 1600))

    async def test_public_b50_reaches_qq_group_image_send(self):
        reply = UserInfo.model_validate({
            "username": "player", "nickname": "测试玩家", "rating": 312,
            "additional_rating": 0, "charts": {"sd": [{
                "song_id": 799, "title": "曲名", "level_index": 3, "type": "SD",
                "level": "13", "level_label": "Master", "achievements": 100.1234, "ra": 312,
            }]},
        })
        with patch.object(DivingFishAPI, "query_user_b50", AsyncMock(return_value=reply)), \
             patch.object(qq_score, "render_score_list", return_value=b"png bytes") as render, \
             patch.object(self.bot, "send_to_group", AsyncMock()) as send:
            await handle_event(self.bot, group_event("/B50 水鱼用户名"))
        send.assert_awaited_once()
        sent = send.await_args.kwargs
        self.assertEqual(sent["group_openid"], "group-openid")
        self.assertEqual(sent["msg_id"], "incoming")
        self.assertEqual(sent["message"].type, "file_image")
        self.assertEqual(sent["message"].data["content"], b"png bytes")
        self.assertIn("100.1234%", "\n".join(render.call_args.args[1]))

    async def test_fish_query_sends_only_the_expected_identity(self):
        config = qq_score.dfconfig
        data = {"username": "p", "nickname": "p", "rating": 0, "additional_rating": 0, "charts": {}}
        with patch.object(config, "divingfish_client_id", "example-id"), \
             patch.object(config, "divingfish_client_secret", "example-secret"), \
             patch.object(DivingFishAPI, "_request", AsyncMock(return_value=data)) as request, \
             patch("nonebot_plugin_maimaidx.core.clients.divingfish.client.get_access_token",
                   AsyncMock(return_value="user-token")) as token:
            user_id = "qq:1234:group:member-openid"
            own = DivingFishAPI(user_id)
            await own.query_user_b50()
            token.assert_awaited_once_with(user_id)
            self.assertEqual(own.headers["Authorization"], "Bearer user-token")
            self.assertEqual(request.await_args.kwargs["json"], {"b50": True})
            public = DivingFishAPI(user_id, "username")
            await public.query_user_b50()
            self.assertNotIn("Authorization", public.headers)
            self.assertEqual(request.await_args.kwargs["json"], {"username": "username", "b50": True})

    async def test_first_write_persists_source_and_keeps_scene_separate(self):
        group = qq_score.identity(self.bot, group_event("b50"))
        private = C2CMessageCreateEvent.model_validate({
            "id": "direct", "content": "b50", "timestamp": "2026-12-01T12:00:00+08:00",
            "author": {"id": "id", "user_openid": "member-openid"},
        })
        c2c = qq_score.identity(self.bot, private)
        self.assertEqual(group, "qq:1234:group:member-openid")
        self.assertNotEqual(group, c2c)
        await update_user(group, service=ServiceName.DIVINGFISH)
        saved = await update_user(c2c, service=ServiceName.LXNS, friend_code=123)
        self.assertEqual(saved.friend_code, 123)
        self.assertEqual((await get_user(c2c)).service, ServiceName.LXNS)
        self.assertEqual((await get_user(group)).service, ServiceName.DIVINGFISH)

    async def test_song_scores_format_waterfish_records(self):
        reply = UserAllRecords.model_validate({
            "username": "p", "nickname": "p", "rating": 100, "additional_rating": 0,
            "records": [{
                "song_id": 799, "title": "曲名", "level_index": 3, "type": "SD",
                "level": "13", "level_label": "Master", "achievements": 99.9999, "ra": 100,
            }],
        })
        with patch.object(DivingFishAPI, "query_user_records", AsyncMock(return_value=reply)) as query, \
             patch.object(qq_score, "render_score_list", return_value=b"song png") as render, \
             patch.object(self.bot, "send_to_group", AsyncMock()) as send:
            await handle_event(self.bot, group_event("/info 799"))
        self.assertEqual(query.await_args.args[0].song_id, 799)
        self.assertIn("曲名  SD 紫 13  99.9999%  Ra 100", render.call_args.args[1])
        self.assertEqual(send.await_args.kwargs["message"].data["content"], b"song png")

    async def test_fish_binding_requires_same_sender_and_session(self):
        config = qq_score.dfconfig
        start_event = group_event("dfbind", "fish-member")
        key = qq_score.binding_key(self.bot, start_event)
        user = User(qqid=key[0])
        with patch.object(config, "divingfish_client_id", "example-id"), \
             patch.object(config, "divingfish_client_secret", "example-secret"), \
             patch.object(qq_score.DivingFishOAuth, "device_authorization", AsyncMock(
                 return_value=SimpleNamespace(verification_uri_complete="https://example.com/bind"))), \
             patch.object(qq_score.DivingFishOAuth, "redeem",
                          AsyncMock(return_value=SimpleNamespace(sub=None))) as redeem, \
             patch.object(qq_score, "get_access_token", AsyncMock(return_value="fish-token")), \
             patch.object(self.bot, "send_to_group", AsyncMock()) as send:
            await handle_event(self.bot, start_event)
            self.assertIn("https://example.com/bind", send.await_args.kwargs["message"])
            with self.assertRaises(qq_score.ScoreInputError):
                await qq_score.bind_fish(user, (user.qqid, "other-room"), "BCDF-GHJK-MNPQ")
            await handle_event(self.bot, group_event("BCDF-GHJK-MNPQ", "other-user"))
            redeem.assert_not_awaited()
            await handle_event(self.bot, group_event("BCDF-GHJK-MNPQ", "fish-member"))
            self.assertIn("水鱼绑定成功", send.await_args.kwargs["message"])
            redeem.assert_awaited_once_with(user.qqid, "BCDF-GHJK-MNPQ")
            self.assertNotIn(key, qq_score.pending)

    async def test_lxns_best50_and_ap50_use_correct_endpoints_without_catalog(self):
        player = SimpleNamespace(name="落雪玩家", rating=123, friend_code=456)
        empty = Best50(standard_total=0, dx_total=0, standard=[], dx=[])
        user = User(qqid="qq:1234:c2c:lx-player", service=ServiceName.LXNS,
                    access_token="access", refresh_token="refresh")
        with patch.object(qq_score.lxnsconfig, "lxns_dev_token", "example-token"), \
             patch.object(qq_score.LxnsAPI, "player", AsyncMock(return_value=player)), \
             patch.object(qq_score.LxnsAPI, "best50", AsyncMock(return_value=empty)) as b50, \
             patch.object(qq_score.LxnsAPI, "ap50", AsyncMock(return_value=empty)) as ap50:
            self.assertIn("落雪 B50", (await best_scores(user, "", ap=False))[0])
            self.assertIn("落雪 AP50", (await best_scores(user, "", ap=True))[0])
        b50.assert_awaited_once_with()
        ap50.assert_awaited_once_with(456)

    async def test_lxns_callback_rejects_other_users_state_and_stores_tokens(self):
        config = qq_score.lxnsconfig
        callback = "https://example.com/callback"
        user = User(qqid="qq:1234:c2c:lx-member")
        key = user.qqid, ""
        with patch.object(config, "lx_client_id", "example-id"), \
             patch.object(config, "lx_client_secret", "example-secret"), \
             patch.object(config, "redirect_uri", callback), \
             patch.object(qq_score.OAuth2, "fetch_token", AsyncMock(
                 return_value=SimpleNamespace(access_token="a", refresh_token="r"))) as fetch, \
             patch.object(qq_score.LxnsAPI, "player", AsyncMock(
                 return_value=SimpleNamespace(friend_code=123))):
            link = (await qq_score.bind_lxns(user, key, "")).splitlines()[-1]
            params = parse_qs(urlsplit(link).query)
            self.assertEqual(params["scope"], ["read_player"])
            self.assertEqual(params["code_challenge_method"], ["S256"])
            with self.assertRaises(qq_score.ScoreInputError):
                await qq_score.bind_lxns(user, key, callback + "?code=ABCD-EFGH-IJKL&state=wrong")
            fetch.assert_not_awaited()
            await qq_score.bind_lxns(user, key, callback + "?code=ABCD-EFGH-IJKL&state=" + params["state"][0])
            fetch.assert_awaited_once()
            self.assertTrue(fetch.await_args.kwargs["code_verifier"])
            saved = await get_user(user.qqid)
            self.assertEqual((saved.service, saved.refresh_token), (ServiceName.LXNS, "r"))
            self.assertNotIn(key, qq_score.pending)
