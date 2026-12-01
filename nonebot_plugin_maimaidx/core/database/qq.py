from sqlalchemy import Column, Enum, MetaData, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import Field, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...core.clients.exceptions import UserNotBindError
from ...config import maiconfig
from ..clients.lxns.models.oauth import OAuth2Token
from ..merge.models import ServiceName, Theme

db = maiconfig.maimaidx_qq_data_dir / "openid.db"

metadata_user = MetaData()


class UserBase(SQLModel):
    __abstract__ = True
    metadata = metadata_user


class User(UserBase, table=True):
    __tablename__ = "qq_openid_user"

    qqid: str = Field(primary_key=True)
    friend_code: int | None = Field(default=None)
    access_token: str | None = Field(default=None)
    refresh_token: str | None = Field(default=None)
    service: ServiceName = Field(
        default=ServiceName.DIVINGFISH, sa_column=Column(Enum(ServiceName))
    )
    theme: Theme = Field(default=Theme.PRISM_PLUS, sa_column=Column(Enum(Theme)))


engine = create_async_engine(f"sqlite+aiosqlite:///{db!s}", echo=False)


async def create_database():
    db.parent.mkdir(parents=True, exist_ok=True)
    async with engine.begin() as connect:
        await connect.run_sync(metadata_user.create_all)
        await connect.execute(update(User).where(User.theme.is_(None)).values(theme=Theme.PRISM_PLUS))
        await connect.execute(update(User).where(User.service.is_(None)).values(service=ServiceName.DIVINGFISH))


async def get_user(qqid: str) -> User:
    async with AsyncSession(engine) as session:
        statement = select(User).where(User.qqid == qqid)
        result = await session.exec(statement)
        user = result.first()
        if user is None:
            raise UserNotBindError
        return user


async def update_user(
    qqid: str,
    *,
    friend_code: int | None = None,
    service: ServiceName | None = None,
    token: OAuth2Token | None = None,
    theme: Theme | None = None,
) -> User:
    update_data = {
        "friend_code": friend_code,
        "service": service,
        "access_token": token.access_token if token else None,
        "refresh_token": token.refresh_token if token else None,
        "theme": theme,
    }
    update_data = {k: v for k, v in update_data.items() if v is not None}

    async with AsyncSession(engine) as session:
        new_user = {"service": ServiceName.DIVINGFISH, "theme": Theme.PRISM_PLUS, **update_data}
        statement = insert(User).values(qqid=qqid, **new_user)
        if update_data:
            statement = statement.on_conflict_do_update(
                index_elements=[User.qqid], set_=update_data
            )
        else:
            statement = statement.on_conflict_do_nothing(index_elements=[User.qqid])
        await session.exec(statement)
        await session.commit()
        return (await session.exec(select(User).where(User.qqid == qqid))).one()


async def delete_user(qqid: str) -> bool:
    async with AsyncSession(engine) as session:
        statement = select(User).where(User.qqid == qqid)
        result = await session.exec(statement)
        if user := result.first():
            await session.delete(user)
            await session.commit()
            return True
        return False
