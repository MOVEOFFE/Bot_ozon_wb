import asyncio
import base64
import logging
import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Optional

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import (
    Column,
    Integer,
    String,
    Boolean,
    DateTime,
    Text,
    ForeignKey,
    BigInteger,
    UniqueConstraint,
    delete,
    event,
    func,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncAttrs
from sqlalchemy.orm import declarative_base, relationship

from config import DATABASE_URL, ADMIN_IDS, TOKEN_ENCRYPTION_KEY

engine = create_async_engine(DATABASE_URL, echo=False, future=True)
async_session = async_sessionmaker(engine, expire_on_commit=False)
Base = declarative_base()


def configure_sqlite_connection(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=15000")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


event.listen(engine.sync_engine, "connect", configure_sqlite_connection)

PLAN_SHOP_LIMITS = {
    "trial": 1,
    "start": 1,
    "basic": 2,
    "business": 4,
    "pro": 8,
    "unlimited": 999,
}

PLAN_QUOTAS = {
    "trial": 50,
    "start": 200,
    "basic": 400,
    "business": 800,
    "pro": 2000,
    "unlimited": 99999,
}

PLAN_RANK = {
    "trial": 0,
    "start": 1,
    "basic": 2,
    "business": 3,
    "pro": 4,
    "unlimited": 5,
}

LOW_QUOTA_THRESHOLD = 15
REFERRAL_BONUS_INVITER = 50
REFERRAL_BONUS_INVITEE = 50
LOG_TEXT_RETENTION_DAYS = 180
RESOLVED_MODERATION_RETENTION_DAYS = 60
CANCELED_PAYMENT_RETENTION_DAYS = 60
PRODUCT_CACHE_RETENTION_DAYS = 14

# Каталог ежемесячных тарифов (подписка)
TARIFFS = {
    "start": {"name": "Старт", "price": 890, "days": 30, "replies": 200, "slots": 1,
              "desc": "Базовые настройки: стиль, глубина дат, стоп-слова, подпись."},
    "basic": {"name": "Базовый", "price": 1690, "days": 30, "replies": 400, "slots": 2,
              "desc": "Оптимально для работы с WB + Ozon."},
    "business": {"name": "Бизнес", "price": 2490, "days": 30, "replies": 800, "slots": 4,
              "desc": "Расширенные лимиты для нескольких магазинов."},
    "pro": {"name": "PRO", "price": 4990, "days": 30, "replies": 2000, "slots": 8,
              "desc": "Максимальные лимиты и слоты."},
}

# Разовые пакеты ответов (add-on, не сгорают)
ADD_ON_PACKAGES = {
    "s": {"name": "Пакет S", "price": 490, "replies": 150},
    "m": {"name": "Пакет M", "price": 890, "replies": 350},
    "l": {"name": "Пакет L", "price": 1690, "replies": 800},
}


class ShopLimitError(ValueError):
    pass


def normalize_marketplace(marketplace: str) -> str:
    mp = (marketplace or "").strip().lower()
    if mp in ("wb", "wildberries"):
        return "wb"
    if mp == "ozon":
        return "ozon"
    return mp


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _get_fernet() -> Optional[Fernet]:
    if not TOKEN_ENCRYPTION_KEY:
        return None
    try:
        return Fernet(TOKEN_ENCRYPTION_KEY.encode())
    except Exception as e:
        logging.error(f"Некорректный TOKEN_ENCRYPTION_KEY: {e}")
        return None


def looks_like_fernet_token(value: Optional[str]) -> bool:
    if not value or not value.startswith("gAAAAA"):
        return False
    try:
        decoded = base64.urlsafe_b64decode(value.encode())
        return len(decoded) >= 73 and decoded[0] == 0x80
    except (ValueError, TypeError):
        return False


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    fernet = _get_fernet()
    if not fernet:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY не задан или некорректен: новые API-ключи не сохранены")
    return fernet.encrypt(value.strip().encode()).decode()


def is_encrypted_secret(value: Optional[str]) -> bool:
    if not value:
        return False
    fernet = _get_fernet()
    if not fernet:
        return False
    try:
        fernet.decrypt(value.encode())
        return True
    except InvalidToken:
        return False


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    fernet = _get_fernet()
    if not fernet:
        if looks_like_fernet_token(value):
            raise RuntimeError("Не задан рабочий TOKEN_ENCRYPTION_KEY для расшифровки API-ключа")
        return value
    try:
        return fernet.decrypt(value.encode()).decode()
    except InvalidToken as exc:
        if looks_like_fernet_token(value):
            raise RuntimeError(
                "API-ключ зашифрован другим TOKEN_ENCRYPTION_KEY. Верните прежний ключ или обновите токен магазина"
            ) from exc
        # Обратная совместимость со старыми ключами, хранившимися открытым текстом.
        return value


class User(AsyncAttrs, Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(BigInteger, unique=True, index=True, nullable=False)
    is_admin = Column(Boolean, default=False)
    first_name = Column(String, nullable=True)
    last_name = Column(String, nullable=True)
    username = Column(String, nullable=True)
    email = Column(String, nullable=True)

    plan = Column(String, default="trial")
    replies_quota_left = Column(Integer, default=50)
    extra_replies_balance = Column(Integer, default=0)
    subscription_until = Column(DateTime, nullable=True)
    expiry_notification_sent = Column(Boolean, default=False)
    low_quota_notified = Column(Boolean, default=False)
    referred_by = Column(BigInteger, nullable=True, index=True)
    referral_rewarded = Column(Boolean, default=False)
    onboarding_nudge_sent = Column(Boolean, default=False)

    created_at = Column(DateTime, default=utcnow_naive)

    shops = relationship("Shop", back_populates="user", cascade="all, delete-orphan")


class Shop(AsyncAttrs, Base):
    __tablename__ = "shops"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(BigInteger, ForeignKey("users.user_id"), nullable=False)
    marketplace = Column(String, nullable=False)
    name = Column(String, nullable=False)

    ozon_client_id = Column(String, nullable=True)
    ozon_api_key_enc = Column(String, nullable=True)
    wb_token_enc = Column(String, nullable=True)

    is_running = Column(Boolean, default=False)
    is_archived = Column(Boolean, default=False)

    max_age_days = Column(Integer, default=3)
    reply_1_star = Column(Boolean, default=False)
    reply_2_star = Column(Boolean, default=False)
    reply_3_star = Column(Boolean, default=False)
    reply_4_star = Column(Boolean, default=False)
    reply_5_star = Column(Boolean, default=True)

    tone_style = Column(String, default="standard")
    signature_text = Column(String, nullable=True)
    stop_words = Column(String, nullable=True)
    ignored_skus = Column(Text, nullable=True)
    custom_instructions = Column(Text, nullable=True)
    moderate_negative = Column(Boolean, default=False)
    reply_questions = Column(Boolean, default=False)
    notify_cycle_summary = Column(Boolean, default=False)
    all_caught_up_notified = Column(Boolean, default=False)
    weekly_report_enabled = Column(Boolean, default=True)
    last_weekly_report_week = Column(String, nullable=True)
    error_streak = Column(Integer, default=0)
    last_error_text = Column(String, nullable=True)

    created_at = Column(DateTime, default=utcnow_naive)

    user = relationship("User", back_populates="shops")
    logs = relationship("ReplyLog", back_populates="shop", cascade="all, delete-orphan")
    processed_reviews = relationship(
        "ProcessedReview", back_populates="shop", cascade="all, delete-orphan"
    )
    pending_approvals = relationship(
        "PendingApproval", back_populates="shop", cascade="all, delete-orphan"
    )


class ReplyLog(AsyncAttrs, Base):
    __tablename__ = "reply_logs"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False)
    marketplace = Column(String, nullable=False)
    product_name = Column(Text, nullable=True)
    rating = Column(Integer, nullable=False)
    review_text = Column(Text, nullable=True)
    reply_text = Column(Text, nullable=False)
    entry_type = Column(String, default="review")
    sku = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)

    shop = relationship("Shop", back_populates="logs")


class ProcessedReview(AsyncAttrs, Base):
    __tablename__ = "processed_reviews"
    __table_args__ = (
        UniqueConstraint("shop_id", "marketplace", "review_id", name="uq_shop_mp_review"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    marketplace = Column(String, nullable=False)
    review_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive)

    shop = relationship("Shop", back_populates="processed_reviews")


class PendingApproval(AsyncAttrs, Base):
    __tablename__ = "pending_approvals"
    __table_args__ = (
        UniqueConstraint("shop_id", "marketplace", "review_id", name="uq_pending_shop_mp_review"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(BigInteger, nullable=False)
    marketplace = Column(String, nullable=False)
    review_id = Column(String, nullable=False)
    product_name = Column(Text, nullable=True)
    rating = Column(Integer, nullable=False)
    review_text = Column(Text, nullable=True)
    proposed_reply = Column(Text, nullable=True)
    review_created_at = Column(DateTime, nullable=True)
    status = Column(String, default="pending")
    created_at = Column(DateTime, default=utcnow_naive)
    sku = Column(String, nullable=True)
    photo_urls = Column(Text, nullable=True)
    entry_type = Column(String, default="review")

    shop = relationship("Shop", back_populates="pending_approvals")


class PendingPayment(AsyncAttrs, Base):
    __tablename__ = "pending_payments"

    id = Column(Integer, primary_key=True, index=True)
    payment_id = Column(String, nullable=False, index=True)
    user_id = Column(BigInteger, nullable=False, index=True)
    item_type = Column(String, nullable=False)
    item_code = Column(String, nullable=False)
    amount = Column(Integer, nullable=False)
    status = Column(String, default="pending")
    created_at = Column(DateTime, default=utcnow_naive)


class PromoCode(AsyncAttrs, Base):
    __tablename__ = "promo_codes"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String, unique=True, index=True, nullable=False)
    promo_type = Column(String, default="plan")
    plan_code = Column(String, nullable=True)
    value = Column(Integer, default=0)
    max_uses = Column(Integer, default=1)
    used_count = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow_naive)


class PromoRedemption(AsyncAttrs, Base):
    __tablename__ = "promo_redemptions"
    __table_args__ = (
        UniqueConstraint("promo_id", "user_id", name="uq_promo_user"),
    )

    id = Column(Integer, primary_key=True, index=True)
    promo_id = Column(Integer, ForeignKey("promo_codes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(BigInteger, nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow_naive)


class ProductCardCache(AsyncAttrs, Base):
    __tablename__ = "product_card_cache"
    __table_args__ = (
        UniqueConstraint("shop_id", "marketplace", "sku", name="uq_card_cache_shop_mp_sku"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id", ondelete="CASCADE"), nullable=False, index=True)
    marketplace = Column(String, nullable=False)
    sku = Column(String, nullable=False)
    context_text = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=utcnow_naive)


def get_decrypted_ozon_key(shop: Shop) -> str:
    return decrypt_secret(shop.ozon_api_key_enc) or ""


def get_decrypted_wb_token(shop: Shop) -> str:
    return decrypt_secret(shop.wb_token_enc) or ""


def _ensure_legacy_schema(sync_conn):
    """Досоздаёт отсутствующие колонки в существующих таблицах и убирает несовместимые служебные таблицы."""
    dialect = sync_conn.dialect

    def existing_columns(table_name: str):
        try:
            rows = sync_conn.exec_driver_sql(f"PRAGMA table_info('{table_name}')").fetchall()
        except Exception:
            return set()
        return {row[1] for row in rows}

    required = {
        "pending_payments": {"payment_id", "user_id", "item_type", "item_code", "amount", "status", "created_at"},
        "promo_codes": {"code", "promo_type", "plan_code", "value", "max_uses", "used_count", "is_active", "created_at"},
    }
    for table_name, need in required.items():
        existing = existing_columns(table_name)
        if existing and not need.issubset(existing):
            try:
                row_count = sync_conn.exec_driver_sql(
                    f"SELECT COUNT(*) FROM '{table_name}'"
                ).scalar()
            except Exception:
                row_count = 0
            if row_count:
                logging.warning(
                    "Таблица %s несовместима со схемой и не пуста (%s строк) — пропускаем, нужна ручная миграция",
                    table_name, row_count,
                )
                continue
            logging.warning("Таблица %s несовместима со схемой и пуста — пересоздаём", table_name)
            sync_conn.exec_driver_sql(f"DROP TABLE '{table_name}'")

    for table in Base.metadata.sorted_tables:
        existing = existing_columns(table.name)
        if not existing:
            continue
        for column in table.columns:
            if column.name in existing:
                continue
            ddl_type = column.type.compile(dialect=dialect)
            default_sql = ""
            default = column.default
            if default is not None and getattr(default, "is_scalar", False):
                value = default.arg
                if isinstance(value, bool):
                    default_sql = f" DEFAULT {1 if value else 0}"
                elif isinstance(value, (int, float)):
                    default_sql = f" DEFAULT {value}"
                elif isinstance(value, str):
                    escaped = value.replace("'", "''")
                    default_sql = f" DEFAULT '{escaped}'"
            sync_conn.exec_driver_sql(
                f"ALTER TABLE '{table.name}' ADD COLUMN '{column.name}' {ddl_type}{default_sql}"
            )
            logging.info("Добавлена колонка %s.%s", table.name, column.name)

    if existing_columns("pending_approvals"):
        try:
            sync_conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_shop_mp_review "
                "ON pending_approvals (shop_id, marketplace, review_id)"
            )
        except Exception as exc:
            logging.warning("Не удалось создать уникальный индекс модерации: %s", exc)

    for tbl in ("processed_reviews", "pending_approvals"):
        if existing_columns(tbl):
            sync_conn.exec_driver_sql(
                f"UPDATE OR IGNORE {tbl} SET marketplace = 'wb' WHERE lower(marketplace) = 'wildberries'"
            )
            sync_conn.exec_driver_sql(
                f"DELETE FROM {tbl} WHERE lower(marketplace) = 'wildberries'"
            )
    if existing_columns("reply_logs"):
        sync_conn.exec_driver_sql(
            "UPDATE reply_logs SET marketplace = 'wb' WHERE lower(marketplace) = 'wildberries'"
        )


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(_ensure_legacy_schema)
        await conn.run_sync(Base.metadata.create_all)
    await migrate_legacy_secrets()

    # Сброс зависших заявок модерации: процесс мог упасть между claim и публикацией.
    async with async_session() as session:
        await session.execute(
            update(PendingApproval)
            .where(PendingApproval.status == "publishing")
            .values(status="pending")
        )
        await session.commit()


async def update_user_email(user_id: int, email: Optional[str]) -> None:
    cleaned = email.strip() if email and email.strip() else None
    async with async_session() as session:
        await session.execute(
            update(User)
            .where(User.user_id == user_id)
            .values(email=cleaned)
        )
        await session.commit()


async def migrate_legacy_secrets():
    if not _get_fernet():
        return
    async with async_session() as session:
        shops = list((await session.execute(select(Shop))).scalars().all())
        changed = False
        for shop in shops:
            for field in ("ozon_api_key_enc", "wb_token_enc"):
                value = getattr(shop, field)
                if not value or is_encrypted_secret(value):
                    continue
                if looks_like_fernet_token(value):
                    logging.error(
                        f"Магазин {shop.id}, поле {field}: ключ зашифрован другим Fernet-ключом; значение не перезаписано"
                    )
                    continue
                setattr(shop, field, encrypt_secret(value))
                changed = True
        if changed:
            await session.commit()
            logging.info("Старые API-ключи маркетплейсов зашифрованы")



async def get_user(user_id: int) -> Optional[User]:
    async with async_session() as session:
        return (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()


async def increment_shop_error_streak(shop_id: int, error_text: str) -> int:
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if not shop:
            return 0
        shop.error_streak = (shop.error_streak or 0) + 1
        shop.last_error_text = error_text
        await session.commit()

        return shop.error_streak


async def reset_shop_error_streak(shop_id: int):
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if not shop:
            return
        shop.error_streak = 0
        shop.last_error_text = None
        await session.commit()



async def create_consistent_db_backup(dest_path: str) -> str:
    def _backup() -> str:
        db_path = engine.url.database
        if not db_path or db_path == ":memory:":
            raise RuntimeError("Бэкап недоступен: база данных в памяти")
        source = sqlite3.connect(db_path)
        try:
            target = sqlite3.connect(dest_path)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        return dest_path
    return await asyncio.to_thread(_backup)


async def get_or_create_user(user_id: int, is_admin: Optional[bool] = None) -> User:
    if is_admin is None:
        is_admin = user_id in ADMIN_IDS

    async with async_session() as session:
        create_stmt = sqlite_insert(User).values(
            user_id=user_id,
            is_admin=is_admin,
            replies_quota_left=99999 if is_admin else 50,
            plan="unlimited" if is_admin else "trial",
        ).on_conflict_do_nothing(index_elements=["user_id"])
        await session.execute(create_stmt)
        await session.commit()


        result = await session.execute(select(User).where(User.user_id == user_id))
        user = result.scalar_one()
        if user.is_admin != is_admin:
            was_admin = user.is_admin
            user.is_admin = is_admin
            if is_admin:
                user.plan = "unlimited"
                user.replies_quota_left = 99999
            elif was_admin and user.plan == "unlimited":
                user.plan = "trial"
                user.subscription_until = None
                user.expiry_notification_sent = False
                user.replies_quota_left = max(0, min(user.replies_quota_left or 0, PLAN_QUOTAS["trial"]))
            await session.commit()

            await session.refresh(user)
        return user


async def update_user_profile(user_id: int, first_name=None, last_name=None, username=None):
    async with async_session() as session:
        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()
        if not user:
            return
        if first_name is not None and user.first_name != first_name:
            user.first_name = first_name
        if last_name is not None and user.last_name != last_name:
            user.last_name = last_name
        if username is not None and user.username != username:
            user.username = username
        await session.commit()



async def get_user_shops(user_id: int, include_archived: bool = False) -> List[Shop]:
    async with async_session() as session:
        if include_archived:
            stmt = select(Shop).where(Shop.user_id == user_id).order_by(Shop.id.asc())
        else:
            stmt = (
                select(Shop)
                .where(Shop.user_id == user_id, Shop.is_archived == False)
                .order_by(Shop.id.asc())
            )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_shop_by_id(shop_id: int, user_id: Optional[int] = None) -> Optional[Shop]:
    async with async_session() as session:
        stmt = select(Shop).where(Shop.id == shop_id)
        if user_id is not None:
            stmt = stmt.where(Shop.user_id == user_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def get_running_shops() -> List[Shop]:
    async with async_session() as session:
        stmt = select(Shop).where(Shop.is_running == True, Shop.is_archived == False)
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def create_shop(
    user_id: int,
    marketplace: str,
    name: str,
    ozon_client_id: Optional[str] = None,
    ozon_api_key: Optional[str] = None,
    wb_token: Optional[str] = None,
) -> Shop:
    async with async_session() as session:
        await session.execute(
            sqlite_insert(User).values(user_id=user_id).on_conflict_do_nothing(index_elements=["user_id"])
        )
        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one()
        count = (
            await session.execute(
                select(func.count(Shop.id)).where(Shop.user_id == user_id, Shop.is_archived == False)
            )
        ).scalar_one() or 0
        max_allowed = (
            999
            if user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS
            else PLAN_SHOP_LIMITS.get(user.plan, 1)
        )
        if count >= max_allowed:
            raise ShopLimitError(f"Достигнут лимит магазинов по тарифу ({count}/{max_allowed})")

        shop = Shop(
            user_id=user_id,
            marketplace=marketplace,
            name=name.strip(),
            ozon_client_id=ozon_client_id.strip() if ozon_client_id else None,
            ozon_api_key_enc=encrypt_secret(ozon_api_key) if ozon_api_key else None,
            wb_token_enc=encrypt_secret(wb_token) if wb_token else None,
            is_running=False,
            is_archived=False,
            max_age_days=3,
            reply_5_star=True,
            tone_style="standard",
        )
        session.add(shop)
        await session.commit()

        await session.refresh(shop)
        return shop


async def update_shop(shop_id: int, user_id: Optional[int] = None, **kwargs) -> Optional[Shop]:
    async with async_session() as session:
        stmt = select(Shop).where(Shop.id == shop_id)
        if user_id is not None:
            stmt = stmt.where(Shop.user_id == user_id)
        result = await session.execute(stmt)
        shop = result.scalar_one_or_none()
        if not shop:
            return None

        for raw_key, value in kwargs.items():
            key = {
                "ozon_api_key": "ozon_api_key_enc",
                "wb_token": "wb_token_enc",
            }.get(raw_key, raw_key)
            if key not in Shop.__table__.columns:
                raise ValueError(f"Unknown Shop field: {raw_key}")
            if key == "ozon_client_id" and isinstance(value, str):
                value = value.strip()
            if key in ("ozon_api_key_enc", "wb_token_enc") and value:
                value = encrypt_secret(value)
            setattr(shop, key, value)

        await session.commit()

        await session.refresh(shop)
        return shop


async def archive_shop(user_id: int, shop_id: int) -> bool:
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if not shop or shop.user_id != user_id:
            return False
        shop.is_archived = True
        shop.is_running = False
        await session.commit()

        return True


async def unarchive_shop(user_id: int, shop_id: int) -> Tuple[bool, str]:
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if not shop or shop.user_id != user_id:
            return False, "Магазин не найден"

        user = await get_or_create_user(user_id)
        shops = await get_user_shops(user_id, include_archived=False)

        if user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS:
            max_slots = 999
        else:
            max_slots = PLAN_SHOP_LIMITS.get(user.plan, 1)

        if len(shops) >= max_slots:
            return False, f"Достигнут лимит активных магазинов по тарифу ({max_slots})."

        shop.is_archived = False
        await session.commit()

        return True, "Магазин восстановлен!"


async def delete_shop(user_id: int, shop_id: int) -> bool:
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if not shop or shop.user_id != user_id:
            return False
        await session.delete(shop)
        await session.commit()

        return True


async def save_reply_log(
    shop_id: int,
    marketplace: str,
    product_name: str,
    rating: int,
    review_text: str,
    reply_text: str,
    entry_type: str = "review",
    sku: Optional[str] = None,
):
    marketplace = normalize_marketplace(marketplace)
    sku_clean = str(sku).strip() if sku is not None and str(sku).strip() else None
    async with async_session() as session:
        log = ReplyLog(
            shop_id=shop_id,
            marketplace=marketplace,
            product_name=product_name,
            rating=rating,
            review_text=review_text,
            reply_text=reply_text,
            entry_type=entry_type,
            sku=sku_clean,
        )
        session.add(log)
        await session.commit()



async def is_review_processed(shop_id: int, marketplace: str, review_id: str) -> bool:
    marketplace = normalize_marketplace(marketplace)
    async with async_session() as session:
        stmt = select(ProcessedReview.id).where(
            ProcessedReview.shop_id == shop_id,
            ProcessedReview.marketplace == marketplace,
            ProcessedReview.review_id == str(review_id),
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none() is not None


async def mark_review_processed(shop_id: int, marketplace: str, review_id: str):
    marketplace = normalize_marketplace(marketplace)
    async with async_session() as session:
        stmt = sqlite_insert(ProcessedReview).values(
            shop_id=shop_id,
            marketplace=marketplace,
            review_id=str(review_id),
        ).on_conflict_do_nothing(index_elements=["shop_id", "marketplace", "review_id"])
        await session.execute(stmt)
        await session.commit()



async def record_published_reply(
    shop_id: int,
    marketplace: str,
    review_id: str,
    product_name: str,
    rating: int,
    review_text: str,
    reply_text: str,
    entry_type: str = "review",
    sku: Optional[str] = None,
) -> bool:
    """Атомарно фиксирует публикацию и сохраняет лог без повторных записей."""
    marketplace = normalize_marketplace(marketplace)
    sku_clean = str(sku).strip() if sku is not None and str(sku).strip() else None
    async with async_session() as session:
        insert_stmt = sqlite_insert(ProcessedReview).values(
            shop_id=shop_id,
            marketplace=marketplace,
            review_id=str(review_id),
        ).on_conflict_do_nothing(index_elements=["shop_id", "marketplace", "review_id"])
        result = await session.execute(insert_stmt)
        created = result.rowcount == 1
        if created:
            session.add(
                ReplyLog(
                    shop_id=shop_id,
                    marketplace=marketplace,
                    product_name=product_name,
                    rating=rating,
                    review_text=review_text,
                    reply_text=reply_text,
                    entry_type=entry_type,
                    sku=sku_clean,
                )
            )
        await session.commit()

        return created


async def get_recent_logs(shop_id: int, limit: int = 5, offset: int = 0) -> List[ReplyLog]:
    async with async_session() as session:
        stmt = (
            select(ReplyLog)
            .where(ReplyLog.shop_id == shop_id)
            .order_by(ReplyLog.id.desc())
            .offset(max(0, offset))
            .limit(max(1, limit))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_shop_reply_count(shop_id: int) -> int:
    async with async_session() as session:
        stmt = select(func.count(ReplyLog.id)).where(ReplyLog.shop_id == shop_id)
        result = await session.execute(stmt)
        return int(result.scalar_one() or 0)


async def set_shop_all_caught_up(shop_id: int, value: bool):
    async with async_session() as session:
        shop = await session.get(Shop, shop_id)
        if shop:
            shop.all_caught_up_notified = value
            await session.commit()



async def decrement_user_quota(user_id: int, amount: int = 1) -> Optional[int]:
    # Оставлено для совместимости; воркеры используют reserve/release + record_published_reply.
    if amount < 0:
        raise ValueError("amount не может быть отрицательным")
    for _ in range(amount):
        if not await reserve_reply_quota(user_id):
            break
    async with async_session() as session:
        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()
        return user.replies_quota_left if user else None


async def reserve_reply_quota(user_id: int) -> Optional[str]:
    """Атомарно резервирует один ответ. Возвращает источник: 'main', 'extra', 'unlimited' или None (нет квоты)."""
    async with async_session() as session:
        result = await session.execute(
            update(User)
            .where(
                User.user_id == user_id,
                User.is_admin == False,
                User.plan != "unlimited",
                User.replies_quota_left > 0,
            )
            .values(replies_quota_left=User.replies_quota_left - 1)
        )
        if result.rowcount == 1:
            await session.commit()

            return "main"

        result = await session.execute(
            update(User)
            .where(
                User.user_id == user_id,
                User.is_admin == False,
                User.plan != "unlimited",
                User.extra_replies_balance > 0,
            )
            .values(extra_replies_balance=User.extra_replies_balance - 1)
        )
        if result.rowcount == 1:
            await session.commit()

            return "extra"

        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()
        if user and (user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS):
            return "unlimited"
        return None


async def release_reply_quota(user_id: int, source: Optional[str] = None):
    async with async_session() as session:
        if source == "extra":
            await session.execute(
                update(User)
                .where(
                    User.user_id == user_id,
                    User.is_admin == False,
                    User.plan != "unlimited",
                )
                .values(extra_replies_balance=func.coalesce(User.extra_replies_balance, 0) + 1)
            )
        else:
            await session.execute(
                update(User)
                .where(
                    User.user_id == user_id,
                    User.is_admin == False,
                    User.plan != "unlimited",
                )
                .values(replies_quota_left=func.max(0, func.coalesce(User.replies_quota_left, 0) + 1))
            )
        await session.commit()



async def get_reply_counts_for_shops(shop_ids: List[int]) -> Dict[int, int]:
    if not shop_ids:
        return {}
    async with async_session() as session:
        result = await session.execute(
            select(ReplyLog.shop_id, func.count(ReplyLog.id))
            .where(ReplyLog.shop_id.in_(shop_ids))
            .group_by(ReplyLog.shop_id)
        )
        return {shop_id: int(count) for shop_id, count in result.all()}


async def get_pending_counts_for_shops(shop_ids: List[int], status: str = "pending") -> Dict[int, int]:
    if not shop_ids:
        return {}
    async with async_session() as session:
        result = await session.execute(
            select(PendingApproval.shop_id, func.count(PendingApproval.id))
            .where(PendingApproval.shop_id.in_(shop_ids), PendingApproval.status == status)
            .group_by(PendingApproval.shop_id)
        )
        return {shop_id: int(count) for shop_id, count in result.all()}


async def check_shop_creation_allowed(user_id: int) -> Tuple[bool, int, int]:
    user = await get_or_create_user(user_id)
    shops = await get_user_shops(user_id, include_archived=False)
    count = len(shops)

    if user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS:
        return True, count, 999

    max_allowed = PLAN_SHOP_LIMITS.get(user.plan, 1)
    return count < max_allowed, count, max_allowed


async def check_shop_launch_allowed(user_id: int, shop_to_launch_id: int) -> Tuple[bool, int, int]:
    user = await get_or_create_user(user_id)
    shops = await get_user_shops(user_id, include_archived=False)

    running_shops = [s for s in shops if s.is_running and s.id != shop_to_launch_id]
    running_count = len(running_shops)

    if user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS:
        return True, running_count, 999

    max_allowed = PLAN_SHOP_LIMITS.get(user.plan, 1)
    return running_count < max_allowed, running_count, max_allowed


async def get_running_shops_stats(user_id: int) -> Tuple[int, int]:
    user = await get_or_create_user(user_id)
    shops = await get_user_shops(user_id, include_archived=False)
    running_count = sum(1 for s in shops if s.is_running)

    if user.is_admin or user.plan == "unlimited" or user_id in ADMIN_IDS:
        return running_count, 99

    return running_count, PLAN_SHOP_LIMITS.get(user.plan, 1)


async def get_user_profile_data(user_id: int) -> dict:
    user = await get_or_create_user(user_id)
    shops = await get_user_shops(user_id, include_archived=False)

    counts = await get_reply_counts_for_shops([shop.id for shop in shops])
    total_replies = sum(counts.values())

    return {
        "is_admin": user.is_admin,
        "plan": user.plan,
        "quota_left": user.replies_quota_left,
        "subscription_until": user.subscription_until,
        "shops_count": len(shops),
        "total_replies": total_replies,
    }


async def downgrade_expired_users() -> List[dict]:
    reports = []
    now = utcnow_naive()
    async with async_session() as session:
        candidates = list(
            (
                await session.execute(
                    select(User).where(
                        User.subscription_until != None,
                        User.subscription_until < now,
                        User.plan != "trial",
                        User.is_admin == False,
                    )
                )
            ).scalars().all()
        )

    for candidate in candidates:
        expected_until = candidate.subscription_until
        async with async_session() as session:
            # Если администратор уже продлил подписку, условное UPDATE ничего не изменит.
            result = await session.execute(
                update(User)
                .where(
                    User.id == candidate.id,
                    User.plan == candidate.plan,
                    User.subscription_until == expected_until,
                    User.subscription_until < now,
                    User.is_admin == False,
                )
                .values(
                    plan="trial",
                    subscription_until=None,
                    expiry_notification_sent=False,
                    replies_quota_left=func.min(
                        func.max(func.coalesce(User.replies_quota_left, 0), 0),
                        PLAN_QUOTAS["trial"],
                    ),
                )
            )
            if result.rowcount != 1:
                continue

            shops = list(
                (
                    await session.execute(
                        select(Shop)
                        .where(Shop.user_id == candidate.user_id, Shop.is_archived == False)
                        .order_by(Shop.is_running.desc(), Shop.id.asc())
                    )
                ).scalars().all()
            )
            archived_names = []
            for idx, shop in enumerate(shops):
                if idx >= PLAN_SHOP_LIMITS["trial"]:
                    shop.is_archived = True
                    shop.is_running = False
                    archived_names.append(shop.name)

            await session.commit()

            reports.append(
                {
                    "user_id": candidate.user_id,
                    "old_plan": candidate.plan,
                    "archived_shops": archived_names,
                }
            )
    return reports


async def get_users_expiring_soon() -> List[User]:
    now = utcnow_naive()
    target_date = now + timedelta(days=2)
    async with async_session() as session:
        stmt = select(User).where(
            User.subscription_until != None,
            User.subscription_until > now,
            User.subscription_until <= target_date,
            User.expiry_notification_sent == False,
            User.is_admin == False,
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def mark_user_expiry_notified(user_id: int):
    async with async_session() as session:
        stmt = select(User).where(User.user_id == user_id)
        res = await session.execute(stmt)
        user = res.scalar_one_or_none()
        if user:
            user.expiry_notification_sent = True
            await session.commit()



# --- АДМИНИСТРАТИВНЫЕ ФУНКЦИИ ---
async def get_admin_metrics() -> dict:
    async with async_session() as session:
        total_users = (await session.execute(select(func.count(User.id)))).scalar_one() or 0
        total_shops = (await session.execute(select(func.count(Shop.id)))).scalar_one() or 0
        active_shops = (
            await session.execute(
                select(func.count(Shop.id)).where(
                    Shop.is_running == True, Shop.is_archived == False
                )
            )
        ).scalar_one() or 0
        total_replies = (await session.execute(select(func.count(ReplyLog.id)))).scalar_one() or 0
        revenue_total = (
            await session.execute(
                select(func.coalesce(func.sum(PendingPayment.amount), 0)).where(PendingPayment.status == "succeeded")
            )
        ).scalar_one() or 0
        since_30d = utcnow_naive() - timedelta(days=30)
        revenue_30d = (
            await session.execute(
                select(func.coalesce(func.sum(PendingPayment.amount), 0)).where(
                    PendingPayment.status == "succeeded",
                    PendingPayment.created_at >= since_30d,
                )
            )
        ).scalar_one() or 0

        return {
            "total_users": int(total_users),
            "total_shops": int(total_shops),
            "active_shops": int(active_shops),
            "total_replies": int(total_replies),
            "revenue_total": int(revenue_total),
            "revenue_30d": int(revenue_30d),
        }


async def search_users(query: str, limit: int = 10) -> List[User]:
    cleaned = (query or "").strip().lstrip("@").strip()
    if not cleaned:
        return []
    q_low = cleaned.lower()
    async with async_session() as session:
        if cleaned.isdigit():
            uid = int(cleaned)
            stmt = (
                select(User)
                .where((User.user_id == uid) | (func.lower(func.coalesce(User.username, "")).contains(q_low)))
                .order_by((User.user_id == uid).desc(), User.id.desc())
                .limit(limit)
            )
            return list((await session.execute(stmt)).scalars().all())
        all_users = list((await session.execute(select(User).order_by(User.id.desc()))).scalars().all())
    matched = []
    for u in all_users:
        haystack = " ".join(p for p in (u.username, u.first_name, u.last_name) if p).lower()
        if q_low in haystack:
            matched.append(u)
            if len(matched) >= limit:
                break
    return matched


async def get_admin_user_details(user_id: int) -> Optional[dict]:
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.user_id == user_id))).scalar_one_or_none()
        if not user:
            return None
        shops = list(
            (await session.execute(select(Shop).where(Shop.user_id == user_id).order_by(Shop.id.asc()))).scalars().all()
        )
        shop_ids = [s.id for s in shops]
        pending_mod = 0
        if shop_ids:
            pending_mod = int(
                (
                    await session.execute(
                        select(func.count(PendingApproval.id)).where(
                            PendingApproval.shop_id.in_(shop_ids),
                            PendingApproval.status == "pending",
                        )
                    )
                ).scalar_one()
                or 0
            )
        recent_payments = list(
            (
                await session.execute(
                    select(PendingPayment)
                    .where(PendingPayment.user_id == user_id)
                    .order_by(PendingPayment.id.desc())
                    .limit(5)
                )
            ).scalars().all()
        )
        paid_total, paid_count = (
            await session.execute(
                select(
                    func.coalesce(func.sum(PendingPayment.amount), 0),
                    func.count(PendingPayment.id),
                ).where(PendingPayment.user_id == user_id, PendingPayment.status == "succeeded")
            )
        ).one()
    reply_counts = await get_reply_counts_for_shops(shop_ids)
    return {
        "user": user,
        "shops": shops,
        "reply_counts": reply_counts,
        "pending_moderation": pending_mod,
        "recent_payments": recent_payments,
        "paid_total": int(paid_total or 0),
        "paid_count": int(paid_count or 0),
    }


async def get_finance_metrics() -> dict:
    now = utcnow_naive()
    day_ago = now - timedelta(days=1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)
    async with async_session() as session:
        succeeded = list(
            (
                await session.execute(
                    select(PendingPayment)
                    .where(PendingPayment.status == "succeeded")
                    .order_by(PendingPayment.id.desc())
                )
            ).scalars().all()
        )
        pending_count = int(
            (
                await session.execute(
                    select(func.count(PendingPayment.id)).where(PendingPayment.status == "pending")
                )
            ).scalar_one()
            or 0
        )
        plan_rows = (
            await session.execute(
                select(User.plan, func.count(User.id))
                .where(User.is_admin == False, User.plan.in_(list(TARIFFS.keys())))
                .group_by(User.plan)
            )
        ).all()

    today_rub = today_count = 0
    week_rub = week_count = 0
    month_rub = month_count = 0
    total_rub = 0
    for p in succeeded:
        amt = int(p.amount or 0)
        total_rub += amt
        if p.created_at is not None:
            if p.created_at >= day_ago:
                today_rub += amt
                today_count += 1
            if p.created_at >= week_ago:
                week_rub += amt
                week_count += 1
            if p.created_at >= month_ago:
                month_rub += amt
                month_count += 1

    return {
        "today_rub": today_rub,
        "today_count": today_count,
        "week_rub": week_rub,
        "week_count": week_count,
        "month_rub": month_rub,
        "month_count": month_count,
        "total_rub": total_rub,
        "total_count": len(succeeded),
        "pending_count": pending_count,
        "plan_counts": {plan: int(cnt) for plan, cnt in plan_rows},
        "recent_succeeded": succeeded[:10],
    }


async def get_promo_codes_page(offset: int = 0, limit: int = 10) -> Tuple[List[PromoCode], int]:
    async with async_session() as session:
        total = int((await session.execute(select(func.count(PromoCode.id)))).scalar_one() or 0)
        promos = list(
            (
                await session.execute(
                    select(PromoCode)
                    .order_by(PromoCode.is_active.desc(), PromoCode.id.desc())
                    .offset(max(0, offset))
                    .limit(max(1, limit))
                )
            ).scalars().all()
        )
        return promos, total


async def toggle_promo_code_active(promo_id: int) -> Optional[PromoCode]:
    async with async_session() as session:
        promo = await session.get(PromoCode, promo_id)
        if not promo:
            return None
        promo.is_active = not bool(promo.is_active)
        await session.commit()
        await session.refresh(promo)
        return promo


def _apply_subscription_to_user(user: User, plan: str, days: int, now: Optional[datetime] = None) -> None:
    now = now or utcnow_naive()
    if plan == "trial":
        user.plan = "trial"
        user.subscription_until = None
        user.expiry_notification_sent = False
        user.replies_quota_left = PLAN_QUOTAS["trial"]
        return

    sub_until = _to_naive_utc(user.subscription_until)
    has_active_paid = user.plan != "trial" and bool(sub_until and sub_until > now)
    same_or_upgrade = has_active_paid and PLAN_RANK.get(plan, 0) >= PLAN_RANK.get(user.plan, 0)
    base_date = sub_until if same_or_upgrade else now

    user.plan = plan
    user.subscription_until = base_date + timedelta(days=days)
    user.expiry_notification_sent = False
    if plan == "unlimited":
        user.replies_quota_left = PLAN_QUOTAS["unlimited"]
        user.low_quota_notified = False
    elif same_or_upgrade:
        # Досрочное продление того же или более высокого тарифа: прибавляем новую квоту к остатку.
        user.replies_quota_left = max(0, user.replies_quota_left or 0) + PLAN_QUOTAS.get(plan, 0)
        if (user.replies_quota_left or 0) + (user.extra_replies_balance or 0) > LOW_QUOTA_THRESHOLD:
            user.low_quota_notified = False
    else:
        user.replies_quota_left = PLAN_QUOTAS.get(plan, 0)
        if (user.replies_quota_left or 0) + (user.extra_replies_balance or 0) > LOW_QUOTA_THRESHOLD:
            user.low_quota_notified = False


async def grant_subscription(user_id: int, plan: str, days: int) -> bool:
    if plan not in PLAN_QUOTAS or days <= 0:
        return False
    async with async_session() as session:
        stmt = select(User).where(User.user_id == user_id)
        res = await session.execute(stmt)
        user = res.scalar_one_or_none()
        if not user:
            return False

        _apply_subscription_to_user(user, plan, days)
        await session.commit()

        return True


async def get_all_user_ids() -> List[int]:
    async with async_session() as session:
        stmt = select(User.user_id)
        res = await session.execute(stmt)
        return [row[0] for row in res.all()]


async def get_users_page(offset: int = 0, limit: int = 10):
    async with async_session() as session:
        total = (await session.execute(select(func.count(User.id)))).scalar_one() or 0
        users = list(
            (
                await session.execute(
                    select(User).order_by(User.id.asc()).offset(max(0, offset)).limit(max(1, limit))
                )
            ).scalars().all()
        )
        shop_counts = {}
        uids = [u.user_id for u in users]
        if uids:
            rows = (
                await session.execute(
                    select(Shop.user_id, func.count(Shop.id))
                    .where(Shop.user_id.in_(uids), Shop.is_archived == False)
                    .group_by(Shop.user_id)
                )
            ).all()
            shop_counts = {uid: int(cnt) for uid, cnt in rows}
        return users, int(total), shop_counts


# --- МОДЕРАЦИЯ ОТЗЫВОВ (премодерация) ---
async def create_pending_approval(
    shop_id: int,
    user_id: int,
    marketplace: str,
    review_id: str,
    product_name: str,
    rating: int,
    review_text: str,
    proposed_reply: str,
    review_created_at=None,
    sku=None,
    photo_urls: Optional[str] = None,
    entry_type: str = "review",
) -> Optional[PendingApproval]:
    marketplace = normalize_marketplace(marketplace)
    async with async_session() as session:
        stmt = (
            sqlite_insert(PendingApproval)
            .values(
                shop_id=shop_id,
                user_id=user_id,
                marketplace=marketplace,
                review_id=str(review_id),
                product_name=product_name,
                rating=rating,
                review_text=review_text,
                proposed_reply=proposed_reply,
                review_created_at=review_created_at,
                status="pending",
                sku=str(sku) if sku is not None else None,
                photo_urls=photo_urls,
                entry_type=entry_type,
            )
            .on_conflict_do_nothing()
        )
        await session.execute(stmt)
        await session.commit()

        result = await session.execute(
            select(PendingApproval).where(
                PendingApproval.shop_id == shop_id,
                PendingApproval.marketplace == marketplace,
                PendingApproval.review_id == str(review_id),
            )
        )
        return result.scalar_one_or_none()


async def get_pending_approval(approval_id: int) -> Optional[PendingApproval]:
    async with async_session() as session:
        return await session.get(PendingApproval, approval_id)


async def get_pending_approvals(shop_id: Optional[int] = None, status: str = "pending") -> List[PendingApproval]:
    async with async_session() as session:
        stmt = select(PendingApproval).order_by(PendingApproval.id.desc())
        if shop_id is not None:
            stmt = stmt.where(PendingApproval.shop_id == shop_id)
        if status:
            stmt = stmt.where(PendingApproval.status == status)
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_pending_approvals_count(shop_id: Optional[int] = None, status: str = "pending") -> int:
    async with async_session() as session:
        stmt = select(func.count(PendingApproval.id))
        if shop_id is not None:
            stmt = stmt.where(PendingApproval.shop_id == shop_id)
        if status:
            stmt = stmt.where(PendingApproval.status == status)
        result = await session.execute(stmt)
        return int(result.scalar_one() or 0)


async def update_pending_approval(approval_id: int, **kwargs) -> Optional[PendingApproval]:
    async with async_session() as session:
        approval = await session.get(PendingApproval, approval_id)
        if not approval:
            return None
        for key, value in kwargs.items():
            if hasattr(approval, key):
                setattr(approval, key, value)
        await session.commit()

        await session.refresh(approval)
        return approval


async def claim_pending_approval(approval_id: int) -> bool:
    """Атомарно переводит заявку из pending в publishing. Возвращает True, если заявку занял этот вызов."""
    async with async_session() as session:
        result = await session.execute(
            update(PendingApproval)
            .where(PendingApproval.id == approval_id, PendingApproval.status == "pending")
            .values(status="publishing")
        )
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()

        return True


async def skip_pending_approval(approval_id: int) -> bool:
    """Атомарно переводит заявку из pending в skipped. Возвращает True, если заявку обновил этот вызов."""
    async with async_session() as session:
        result = await session.execute(
            update(PendingApproval)
            .where(PendingApproval.id == approval_id, PendingApproval.status == "pending")
            .values(status="skipped")
        )
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()

        return True


async def update_pending_approval_reply(approval_id: int, proposed_reply: str) -> bool:
    """Атомарно обновляет черновой ответ только если заявка ещё в статусе pending."""
    async with async_session() as session:
        result = await session.execute(
            update(PendingApproval)
            .where(PendingApproval.id == approval_id, PendingApproval.status == "pending")
            .values(proposed_reply=proposed_reply)
        )
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()

        return True


async def is_review_pending(shop_id: int, marketplace: str, review_id: str) -> bool:
    marketplace = normalize_marketplace(marketplace)
    async with async_session() as session:
        stmt = select(PendingApproval.id).where(
            PendingApproval.shop_id == shop_id,
            PendingApproval.marketplace == marketplace,
            PendingApproval.review_id == str(review_id),
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none() is not None


# --- ПЛАТЕЖИ И ПРОМОКОДЫ ---
async def create_pending_payment(payment_id: str, user_id: int, item_type: str, item_code: str, amount: int) -> PendingPayment:
    async with async_session() as session:
        payment = PendingPayment(
            payment_id=str(payment_id),
            user_id=user_id,
            item_type=item_type,
            item_code=item_code,
            amount=amount,
            status="pending",
        )
        session.add(payment)
        await session.commit()

        await session.refresh(payment)
        return payment


async def get_pending_payment_by_payment_id(payment_id: str) -> Optional[PendingPayment]:
    async with async_session() as session:
        stmt = select(PendingPayment).where(PendingPayment.payment_id == str(payment_id))
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def get_pending_payment_by_id(payment_row_id: int) -> Optional[PendingPayment]:
    async with async_session() as session:
        return await session.get(PendingPayment, payment_row_id)


async def get_pending_payments(status: str = "pending") -> List[PendingPayment]:
    async with async_session() as session:
        stmt = select(PendingPayment).where(PendingPayment.status == status)
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def update_pending_payment(payment_row_id: int, **kwargs) -> Optional[PendingPayment]:
    async with async_session() as session:
        payment = await session.get(PendingPayment, payment_row_id)
        if not payment:
            return None
        for key, value in kwargs.items():
            if hasattr(payment, key):
                setattr(payment, key, value)
        await session.commit()

        await session.refresh(payment)
        return payment


async def update_pending_payment_conditional(payment_row_id: int, from_status: str, to_status: str) -> bool:
    """Атомарно меняет статус платежа из from_status в to_status. Возвращает True, если обновил ровно одну строку."""
    async with async_session() as session:
        result = await session.execute(
            update(PendingPayment)
            .where(PendingPayment.id == payment_row_id, PendingPayment.status == from_status)
            .values(status=to_status)
        )
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()

        return True


async def get_promo_code(code: str) -> Optional[PromoCode]:
    async with async_session() as session:
        stmt = select(PromoCode).where(PromoCode.code == str(code).strip().upper())
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def use_promo_code(code: str, user_id: int) -> Optional[PromoCode]:
    normalized = str(code).strip().upper()
    async with async_session() as session:
        promo = (
            await session.execute(select(PromoCode).where(PromoCode.code == normalized))
        ).scalar_one_or_none()
        if not promo or not promo.is_active:
            return None

        ins_result = await session.execute(
            sqlite_insert(PromoRedemption)
            .values(promo_id=promo.id, user_id=user_id)
            .on_conflict_do_nothing()
        )
        if ins_result.rowcount == 0:
            # Пользователь уже активировал этот промокод.
            return None

        upd_result = await session.execute(
            update(PromoCode)
            .where(
                PromoCode.id == promo.id,
                PromoCode.is_active == True,
                ((PromoCode.max_uses == 0) | (PromoCode.used_count < PromoCode.max_uses)),
            )
            .values(used_count=PromoCode.used_count + 1)
        )
        if upd_result.rowcount != 1:
            await session.rollback()
            return None

        await session.commit()

        return (
            await session.execute(select(PromoCode).where(PromoCode.id == promo.id))
        ).scalar_one_or_none()


async def redeem_promo_code(code: str, user_id: int) -> Tuple[bool, str, Optional[PromoCode]]:
    """Атомарно проверяет, погашает промокод и начисляет бонус пользователю в одной транзакции."""
    normalized = str(code).strip().upper()
    async with async_session() as session:
        is_admin = user_id in ADMIN_IDS
        await session.execute(
            sqlite_insert(User)
            .values(
                user_id=user_id,
                is_admin=is_admin,
                replies_quota_left=99999 if is_admin else PLAN_QUOTAS["trial"],
                plan="unlimited" if is_admin else "trial",
            )
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one()

        promo = (
            await session.execute(select(PromoCode).where(PromoCode.code == normalized))
        ).scalar_one_or_none()
        if not promo or not promo.is_active or (promo.max_uses > 0 and promo.used_count >= promo.max_uses):
            await session.rollback()
            return False, "❌ Промокод не найден или недействителен.", None

        now = utcnow_naive()
        if promo.promo_type == "replies":
            if (promo.value or 0) <= 0:
                await session.rollback()
                return False, "❌ Промокод недействителен.", None
        elif promo.promo_type == "plan":
            if promo.plan_code not in PLAN_QUOTAS:
                await session.rollback()
                return False, "❌ Промокод недействителен: тариф не найден.", None
            sub_until = _to_naive_utc(user.subscription_until)
            has_active = user.is_admin or user.plan == "unlimited" or (
                user.plan != "trial" and bool(sub_until and sub_until > now)
            )
            current_plan = "unlimited" if user.is_admin else user.plan
            if has_active and PLAN_RANK.get(current_plan, 0) > PLAN_RANK.get(promo.plan_code, 0):
                await session.rollback()
                return (
                    False,
                    "❌ У вас уже активен более высокий тариф. Вы сможете применить этот промокод после окончания текущей подписки.",
                    None,
                )
        else:
            await session.rollback()
            return False, "❌ Неизвестный тип промокода.", None

        ins_result = await session.execute(
            sqlite_insert(PromoRedemption)
            .values(promo_id=promo.id, user_id=user_id)
            .on_conflict_do_nothing()
        )
        if ins_result.rowcount == 0:
            await session.rollback()
            return False, "❌ Вы уже активировали этот промокод.", None

        upd_result = await session.execute(
            update(PromoCode)
            .where(
                PromoCode.id == promo.id,
                PromoCode.is_active == True,
                ((PromoCode.max_uses == 0) | (PromoCode.used_count < PromoCode.max_uses)),
            )
            .values(used_count=PromoCode.used_count + 1)
        )
        if upd_result.rowcount != 1:
            await session.rollback()
            return False, "❌ Лимит активаций промокода исчерпан.", None

        if promo.promo_type == "replies":
            user.extra_replies_balance = (user.extra_replies_balance or 0) + promo.value
            if (user.replies_quota_left or 0) + (user.extra_replies_balance or 0) > LOW_QUOTA_THRESHOLD:
                user.low_quota_notified = False
        else:
            _apply_subscription_to_user(user, promo.plan_code, promo.value or 30, now=now)

        await session.commit()

        await session.refresh(promo)
        return True, "", promo


async def add_extra_replies(user_id: int, amount: int):
    async with async_session() as session:
        values = {"extra_replies_balance": func.coalesce(User.extra_replies_balance, 0) + amount}
        if amount > 0:
            values["low_quota_notified"] = False
        await session.execute(
            update(User)
            .where(User.user_id == user_id)
            .values(**values)
        )
        await session.commit()



async def check_and_mark_low_quota_warning(user_id: int, threshold: int = LOW_QUOTA_THRESHOLD) -> Optional[int]:
    """Если у пользователя осталось <= threshold ответов (>0) и уведомление ещё не отправлялось, помечает и возвращает остаток."""
    if user_id in ADMIN_IDS:
        return None
    async with async_session() as session:
        user = (
            await session.execute(select(User).where(User.user_id == user_id))
        ).scalar_one_or_none()
        if not user or user.is_admin or user.plan == "unlimited" or user.low_quota_notified:
            return None
        total_left = max(0, user.replies_quota_left or 0) + max(0, user.extra_replies_balance or 0)
        if not (0 < total_left <= threshold):
            return None
        result = await session.execute(
            update(User)
            .where(User.id == user.id, func.coalesce(User.low_quota_notified, False) == False)
            .values(low_quota_notified=True)
        )
        if result.rowcount == 1:
            await session.commit()

            return total_left
        return None


async def get_shop_analytics(shop_id: int, days: int = 30) -> dict:
    """Возвращает статистику ответов магазина за период: по звёздам, вопросам и топ негативных товаров."""
    async with async_session() as session:
        stmt = select(ReplyLog).where(ReplyLog.shop_id == shop_id)
        if days > 0:
            stmt = stmt.where(ReplyLog.created_at >= utcnow_naive() - timedelta(days=days))
        rows = list((await session.execute(stmt)).scalars().all())

    by_star = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    review_count = 0
    question_count = 0
    rating_sum = 0
    neg_by_product: Dict[str, int] = {}

    for row in rows:
        if (getattr(row, "entry_type", "review") or "review") == "question" or (row.rating or 0) == 0:
            question_count += 1
            continue
        review_count += 1
        rating_sum += row.rating
        if row.rating in by_star:
            by_star[row.rating] += 1
        if 1 <= row.rating <= 3:
            pname = (row.product_name or "Без названия").strip() or "Без названия"
            sku_val = (getattr(row, "sku", None) or "").strip()
            label = f"{pname} (арт. {sku_val})" if sku_val else pname
            neg_by_product[label] = neg_by_product.get(label, 0) + 1

    avg_rating = round(rating_sum / review_count, 2) if review_count else 0.0
    top_negative = sorted(neg_by_product.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    return {
        "review_count": review_count,
        "question_count": question_count,
        "avg_rating": avg_rating,
        "by_star": by_star,
        "top_negative": top_negative,
    }


async def get_shops_due_for_weekly_report(week_key: str) -> List[Shop]:
    async with async_session() as session:
        stmt = (
            select(Shop)
            .where(
                Shop.is_archived == False,
                func.coalesce(Shop.weekly_report_enabled, True) == True,
                (Shop.last_weekly_report_week == None) | (Shop.last_weekly_report_week != week_key),
            )
            .order_by(Shop.id.asc())
        )
        return list((await session.execute(stmt)).scalars().all())


async def mark_shop_weekly_report_sent(shop_id: int, week_key: str) -> None:
    async with async_session() as session:
        await session.execute(
            update(Shop).where(Shop.id == shop_id).values(last_weekly_report_week=week_key)
        )
        await session.commit()


async def get_weekly_digest_data(shop_id: int, days: int = 7) -> dict:
    cutoff = utcnow_naive() - timedelta(days=days)
    async with async_session() as session:
        log_rows = list(
            (
                await session.execute(
                    select(ReplyLog).where(
                        ReplyLog.shop_id == shop_id,
                        ReplyLog.created_at >= cutoff,
                    )
                )
            ).scalars().all()
        )
        pending_rows = list(
            (
                await session.execute(
                    select(PendingApproval).where(
                        PendingApproval.shop_id == shop_id,
                        PendingApproval.status == "pending",
                        PendingApproval.created_at >= cutoff,
                    )
                )
            ).scalars().all()
        )

    by_star = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
    replied_count = 0
    question_count = 0
    pending_negative_count = 0
    empty_negative_count = 0
    grouped: Dict[Tuple[str, str], dict] = {}

    def _add_negative(sku_raw: Optional[str], pname_raw: Optional[str], rating: int, text_raw: Optional[str]):
        nonlocal empty_negative_count
        sku_clean = (sku_raw or "").strip()
        pname_clean = (pname_raw or "Без названия").strip() or "Без названия"
        key = (sku_clean, pname_clean)
        bucket = grouped.setdefault(
            key,
            {
                "sku": sku_clean or None,
                "product_name": pname_clean,
                "count": 0,
                "empty_count": 0,
                "ratings": [],
                "sample_texts": [],
            },
        )
        bucket["count"] += 1
        bucket["ratings"].append(rating)
        text_clean = (text_raw or "").strip()
        if not text_clean or text_clean == "Без текста":
            bucket["empty_count"] += 1
            empty_negative_count += 1
        elif len(bucket["sample_texts"]) < 6:
            snippet = text_clean if len(text_clean) <= 280 else text_clean[:277].rstrip() + "…"
            bucket["sample_texts"].append(f"[{rating}★] {snippet}")

    for row in log_rows:
        etype = getattr(row, "entry_type", "review") or "review"
        rating = int(row.rating or 0)
        if etype == "question" or rating == 0:
            question_count += 1
            continue
        replied_count += 1
        if rating in by_star:
            by_star[rating] += 1
        if 1 <= rating <= 3:
            _add_negative(getattr(row, "sku", None), row.product_name, rating, row.review_text)

    for prow in pending_rows:
        etype = getattr(prow, "entry_type", "review") or "review"
        rating = int(prow.rating or 0)
        if etype == "question" or rating == 0:
            continue
        if 1 <= rating <= 3:
            pending_negative_count += 1
            _add_negative(getattr(prow, "sku", None), prow.product_name, rating, prow.review_text)

    negative_replied_count = by_star[1] + by_star[2] + by_star[3]
    negative_total_count = negative_replied_count + pending_negative_count
    problem_products = sorted(grouped.values(), key=lambda item: (-item["count"], item["product_name"]))

    return {
        "replied_count": replied_count,
        "question_count": question_count,
        "by_star": by_star,
        "negative_replied_count": negative_replied_count,
        "pending_negative_count": pending_negative_count,
        "negative_total_count": negative_total_count,
        "empty_negative_count": empty_negative_count,
        "problem_products": problem_products,
    }


async def get_cached_product_context(shop_id: int, marketplace: str, sku: str) -> Optional[str]:
    mp = normalize_marketplace(marketplace)
    sku_clean = str(sku or "").strip()
    if not sku_clean:
        return None
    async with async_session() as session:
        row = (
            await session.execute(
                select(ProductCardCache).where(
                    ProductCardCache.shop_id == shop_id,
                    ProductCardCache.marketplace == mp,
                    ProductCardCache.sku == sku_clean,
                )
            )
        ).scalar_one_or_none()
        if not row:
            return None
        ttl = timedelta(days=7) if row.context_text else timedelta(hours=24)
        updated = _to_naive_utc(row.updated_at)
        if updated and utcnow_naive() - updated > ttl:
            return None
        return row.context_text or ""


async def set_cached_product_context(shop_id: int, marketplace: str, sku: str, context_text: str) -> None:
    mp = normalize_marketplace(marketplace)
    sku_clean = str(sku or "").strip()
    if not sku_clean:
        return
    now = utcnow_naive()
    text_val = context_text or ""
    async with async_session() as session:
        stmt = (
            sqlite_insert(ProductCardCache)
            .values(
                shop_id=shop_id,
                marketplace=mp,
                sku=sku_clean,
                context_text=text_val,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["shop_id", "marketplace", "sku"],
                set_={"context_text": text_val, "updated_at": now},
            )
        )
        await session.execute(stmt)
        await session.commit()


async def clear_shop_product_cache(shop_id: int) -> None:
    async with async_session() as session:
        await session.execute(delete(ProductCardCache).where(ProductCardCache.shop_id == shop_id))
        await session.commit()


async def apply_referral_for_new_user(new_user_id: int, inviter_id: int) -> bool:
    if not inviter_id or inviter_id <= 0 or new_user_id == inviter_id:
        return False
    async with async_session() as session:
        inviter = (
            await session.execute(select(User.id).where(User.user_id == inviter_id))
        ).scalar_one_or_none()
        if inviter is None:
            return False
        result = await session.execute(
            update(User)
            .where(User.user_id == new_user_id, User.referred_by == None)
            .values(
                referred_by=inviter_id,
                referral_rewarded=False,
                extra_replies_balance=func.coalesce(User.extra_replies_balance, 0) + REFERRAL_BONUS_INVITEE,
                low_quota_notified=False,
            )
        )
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()
        return True


async def reward_referrer_on_first_payment(invitee_user_id: int) -> Optional[int]:
    async with async_session() as session:
        invitee = (
            await session.execute(select(User).where(User.user_id == invitee_user_id))
        ).scalar_one_or_none()
        if not invitee or not invitee.referred_by or invitee.referral_rewarded:
            return None
        inviter_id = int(invitee.referred_by)
        upd = await session.execute(
            update(User)
            .where(
                User.user_id == invitee_user_id,
                User.referred_by == inviter_id,
                func.coalesce(User.referral_rewarded, False) == False,
            )
            .values(referral_rewarded=True)
        )
        if upd.rowcount != 1:
            await session.rollback()
            return None
        inv_upd = await session.execute(
            update(User)
            .where(User.user_id == inviter_id)
            .values(
                extra_replies_balance=func.coalesce(User.extra_replies_balance, 0) + REFERRAL_BONUS_INVITER,
                low_quota_notified=False,
            )
        )
        await session.commit()
        return inviter_id if inv_upd.rowcount == 1 else None


async def get_referral_stats(user_id: int) -> dict:
    async with async_session() as session:
        invited_cnt = int(
            (await session.execute(select(func.count(User.id)).where(User.referred_by == user_id))).scalar_one() or 0
        )
        rewarded_cnt = int(
            (
                await session.execute(
                    select(func.count(User.id)).where(
                        User.referred_by == user_id,
                        User.referral_rewarded == True,
                    )
                )
            ).scalar_one()
            or 0
        )
    return {
        "invited_count": invited_cnt,
        "rewarded_count": rewarded_cnt,
        "earned_replies": rewarded_cnt * REFERRAL_BONUS_INVITER,
    }


async def get_users_due_for_onboarding_nudge(now: Optional[datetime] = None) -> List[User]:
    now = now or utcnow_naive()
    min_age = now - timedelta(hours=24)
    max_age = now - timedelta(hours=72)
    async with async_session() as session:
        stmt = select(User).where(
            User.is_admin == False,
            func.coalesce(User.onboarding_nudge_sent, False) == False,
            User.created_at != None,
            User.created_at <= min_age,
            User.created_at >= max_age,
            ~select(Shop.id).where(Shop.user_id == User.user_id).exists(),
        )
        return list((await session.execute(stmt)).scalars().all())


async def mark_user_onboarding_nudge_sent(user_id: int) -> None:
    async with async_session() as session:
        await session.execute(
            update(User).where(User.user_id == user_id).values(onboarding_nudge_sent=True)
        )
        await session.commit()


async def cleanup_old_db_records(now: Optional[datetime] = None, log_text_days: int = LOG_TEXT_RETENTION_DAYS) -> dict:
    now = now or utcnow_naive()
    log_cutoff = now - timedelta(days=log_text_days)
    mod_cutoff = now - timedelta(days=RESOLVED_MODERATION_RETENTION_DAYS)
    pay_cutoff = now - timedelta(days=CANCELED_PAYMENT_RETENTION_DAYS)
    cache_cutoff = now - timedelta(days=PRODUCT_CACHE_RETENTION_DAYS)

    async with async_session() as session:
        res_logs = await session.execute(
            update(ReplyLog)
            .where(
                ReplyLog.created_at < log_cutoff,
                (ReplyLog.review_text != None) | (ReplyLog.reply_text != ""),
            )
            .values(review_text=None, reply_text="")
        )
        res_mod = await session.execute(
            delete(PendingApproval).where(
                PendingApproval.status.in_(["approved", "skipped", "failed"]),
                PendingApproval.created_at < mod_cutoff,
            )
        )
        res_pay = await session.execute(
            delete(PendingPayment).where(
                PendingPayment.status == "canceled",
                PendingPayment.created_at < pay_cutoff,
            )
        )
        res_cache = await session.execute(
            delete(ProductCardCache).where(ProductCardCache.updated_at < cache_cutoff)
        )
        await session.commit()

    return {
        "trimmed_logs": res_logs.rowcount or 0,
        "deleted_approvals": res_mod.rowcount or 0,
        "deleted_payments": res_pay.rowcount or 0,
        "deleted_cache": res_cache.rowcount or 0,
    }


async def vacuum_database() -> bool:
    db_path = engine.url.database
    if not db_path or db_path == ":memory:":
        return False

    def _vacuum() -> bool:
        try:
            conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
            try:
                conn.execute("PRAGMA optimize")
                conn.execute("VACUUM")
            finally:
                conn.close()
            return True
        except Exception as exc:
            logging.warning(f"VACUUM базы данных не выполнен: {exc}")
            return False

    return await asyncio.to_thread(_vacuum)


async def create_promo_code(code: str, promo_type: str = "plan", plan_code: Optional[str] = None, value: int = 0, max_uses: int = 1, is_active: bool = True) -> PromoCode:
    async with async_session() as session:
        promo = PromoCode(
            code=str(code).strip().upper(),
            promo_type=promo_type,
            plan_code=plan_code,
            value=value,
            max_uses=max_uses,
            used_count=0,
            is_active=is_active,
        )
        session.add(promo)
        await session.commit()

        await session.refresh(promo)
        return promo
