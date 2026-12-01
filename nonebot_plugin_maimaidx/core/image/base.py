from PIL import Image, ImageDraw

from ...constants import COMBO_MAP, RANK_MAP, SYNC_MAP
from ...resources import FOTNEWRODIN, SIYUAN, TBFONT, pic_dir
from ..merge.models import PlayedResult, Theme
from ..service import mai
from ..utils.calc import dx_score
from .assets import AssetsImage
from .tools import DrawText, song_chart


def get_char_width(o: int) -> int:
    widths = [
        (126, 1),
        (159, 0),
        (687, 1),
        (710, 0),
        (711, 1),
        (727, 0),
        (733, 1),
        (879, 0),
        (1154, 1),
        (1161, 0),
        (4347, 1),
        (4447, 2),
        (7467, 1),
        (7521, 0),
        (8369, 1),
        (8426, 0),
        (9000, 1),
        (9002, 2),
        (11021, 1),
        (12350, 2),
        (12351, 1),
        (12438, 2),
        (12442, 0),
        (19893, 2),
        (19967, 1),
        (55203, 2),
        (63743, 1),
        (64106, 2),
        (65039, 1),
        (65059, 0),
        (65131, 2),
        (65279, 1),
        (65376, 2),
        (65500, 1),
        (65510, 2),
        (120831, 1),
        (262141, 2),
        (1114109, 1),
    ]
    if o == 0xE or o == 0xF:
        return 0
    for num, wid in widths:
        if o <= num:
            return wid
    return 1


def coloum_width(s: str) -> int:
    res = 0
    for ch in s:
        res += get_char_width(ord(ch))
    return res


def change_column_width(s: str, len: int) -> str:
    res = 0
    slist = []
    for ch in s:
        res += get_char_width(ord(ch))
        if res <= len:
            slist.append(ch)
    return "".join(slist)


class ScoreBaseImage(AssetsImage):
    theme = Theme.PRISM_PLUS
    b50_tiles = ("basic", "advanced", "expert", "master", "remaster")

    def __init__(
        self, image: Image.Image = None, theme: Theme = Theme.PRISM_PLUS
    ) -> None:
        super().__init__()
        self._im = image
        self.theme = theme
        dr = ImageDraw.Draw(self._im)
        self._sy = DrawText(dr, SIYUAN)
        self._tb = DrawText(dr, TBFONT)
        self._fot = DrawText(dr, FOTNEWRODIN)

        self._title_bg = self._themed_image(theme, "title.png")
        self._title_lengthen_bg = self._themed_image(theme, "title_lengthen.png")
        self._score_sprites: dict[str, Image.Image] = {}

    def _score_sprite(self, filename: str) -> Image.Image:
        if filename not in self._score_sprites:
            self._score_sprites[filename] = self._open_image(pic_dir / filename)
        return self._score_sprites[filename]

    def whiledraw(self, data: list[PlayedResult], dx: bool = False, list_y: int = 0):
        gap = 114
        dx_step = 276
        start_x = 16

        if list_y == 0:
            initial_y = 1085 if dx else 235
        else:
            initial_y = list_y
        for num, info in enumerate(data):
            row, col = divmod(num, 5)
            x = start_x + col * dx_step
            y = initial_y + row * gap

            cover = Image.open(song_chart(info.song_id)).resize((75, 75))
            type_ = Image.open(pic_dir / f"{info.type.upper()}.png").resize((37, 14))
            tile = self.b50_tiles[info.level_index]
            self._im.alpha_composite(self._score_sprite(f"b50_score_{tile}.png"), (x, y))
            self._im.alpha_composite(cover, (x + 12, y + 12))
            self._im.alpha_composite(type_, (x + 51, y + 91))
            if info.rate:
                rank = RANK_MAP.get(info.rate, info.rate)
                rate = self._score_sprite(
                    f"{self.theme.value}/UI_TTR_Rank_{rank}.png"
                ).resize((63, 28))
                self._im.alpha_composite(rate, (x + 92, y + 78))
            if info.fc:
                fc = Image.open(
                    pic_dir / f"UI_MSS_MBase_Icon_{COMBO_MAP[info.fc]}.png"
                ).resize((34, 34))
                self._im.alpha_composite(fc, (x + 154, y + 77))
            if info.fs:
                fs = Image.open(
                    pic_dir / f"UI_MSS_MBase_Icon_{SYNC_MAP[info.fs]}.png"
                ).resize((34, 34))
                self._im.alpha_composite(fs, (x + 185, y + 77))

            catalog = getattr(mai, "total_list", None)
            song = catalog.by_id(info.song_id) if catalog is not None else None
            chart = next(
                (diff for diff in song.difficulties if diff.level_index == info.level_index),
                None,
            ) if song is not None else None
            max_dx_score = chart.dx_score if chart is not None else 0
            dx_star = dx_score(info.dx_score / max_dx_score * 100) if max_dx_score else info.dx_star
            if dx_star is not None and 1 <= dx_star <= 5:
                star = self._score_sprite(f"UI_GAM_Gauge_DXScoreIcon_0{dx_star}.png")
                self._im.alpha_composite(
                    star.resize((47, 26)), (x + 217, y + 80)
                )

            self._tb.draw(
                x + 26,
                y + 98,
                13,
                info.song_id,
                self._id_text_color[info.level_index],
                anchor="mm",
            )

            title = info.song_name
            if coloum_width(title) > 18:
                title = change_column_width(title, 17) + "..."
            self._sy.draw(
                x + 93,
                y + 14,
                14,
                title,
                self._diff_text_color[info.level_index],
                anchor="lm",
            )
            self._tb.draw(
                x + 93,
                y + 38,
                30,
                f"{info.achievements:.4f}%",
                self._diff_text_color[info.level_index],
                anchor="lm",
            )
            self._tb.draw(
                x + 219,
                y + 65,
                15,
                f"{info.dx_score}/{max_dx_score}" if max_dx_score else str(info.dx_score),
                self._diff_text_color[info.level_index],
                anchor="mm",
            )

            ds = chart.level_value if chart is not None else info.level_value
            self._tb.draw(
                x + 93,
                y + 65,
                15,
                f"{ds} -> {info.rating}" if ds else f"Ra {info.rating}",
                self._diff_text_color[info.level_index],
                anchor="lm",
            )
