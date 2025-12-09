# main.py
import os
import asyncio
import random
import secrets
import csv
import io
from datetime import datetime, timedelta
from typing import Optional, Tuple, List, Dict

from aiogram import Bot, Dispatcher, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, BufferedInputFile
import asyncpg
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "@NikolaiNikitenok")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WINNERS_COUNT = int(os.getenv("WINNERS_COUNT", "3"))

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN not set in environment")

# Enable HTML parse mode globally so markup renders consistently
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# =========================================
# DB helpers (asyncpg pool)
# =========================================
async def create_db_pool():
    dsn = f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    return await asyncpg.create_pool(dsn, min_size=1, max_size=5)


async def init_db(pool: asyncpg.pool.Pool):
    async with pool.acquire() as conn:
        # Таблица пользователей (обновлена для поддержки розыгрышей)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                invited_by BIGINT REFERENCES users(user_id) ON DELETE SET NULL,
                confirmed_referrals INT DEFAULT 0,
                is_subscribed BOOLEAN DEFAULT FALSE,
                is_participant BOOLEAN DEFAULT FALSE,
                referral_code TEXT UNIQUE,
                username TEXT,
                current_raffle_id INT REFERENCES raffles(id) ON DELETE SET NULL
            );
            """
        )
        
        # Таблица розыгрышей
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raffles (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMP DEFAULT NOW(),
                start_time TIMESTAMP NOT NULL,
                end_time TIMESTAMP NOT NULL,
                description TEXT,
                admin_link TEXT UNIQUE,
                status TEXT DEFAULT 'active',
                created_by BIGINT NOT NULL,
                end_notifications_sent BOOLEAN DEFAULT FALSE,
                min_referrals INT DEFAULT 0,
                max_referrals INT DEFAULT NULL,
                backup_winners_count INT DEFAULT 0
            );
            """
        )
        
        # Таблица истории изменений розыгрышей
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raffle_changes_log (
                id SERIAL PRIMARY KEY,
                raffle_id INT REFERENCES raffles(id) ON DELETE CASCADE,
                changed_by BIGINT NOT NULL,
                change_type TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                changed_at TIMESTAMP DEFAULT NOW()
            );
            """
        )
        
        # Таблица забаненных пользователей
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                banned_by BIGINT NOT NULL,
                reason TEXT,
                banned_at TIMESTAMP DEFAULT NOW()
            );
            """
        )
        
        # Таблица шаблонов розыгрышей
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raffle_templates (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                start_time_offset_hours INT DEFAULT 0,
                duration_hours INT DEFAULT 168,
                channels TEXT[],
                min_referrals INT DEFAULT 0,
                max_referrals INT DEFAULT NULL,
                created_by BIGINT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            );
            """
        )
        
        # Таблица каналов-условий для розыгрышей
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raffle_channels (
                id SERIAL PRIMARY KEY,
                raffle_id INT REFERENCES raffles(id) ON DELETE CASCADE,
                channel_username TEXT NOT NULL,
                UNIQUE(raffle_id, channel_username)
            );
            """
        )
        
        # Обновляем существующие таблицы (добавляем колонку если её нет)
        try:
            await conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS current_raffle_id INT REFERENCES raffles(id) ON DELETE SET NULL;"
            )
        except Exception:
            pass  # Колонка уже существует
        
        try:
            await conn.execute(
                "ALTER TABLE raffles ADD COLUMN IF NOT EXISTS end_notifications_sent BOOLEAN DEFAULT FALSE;"
            )
        except Exception:
            pass  # Колонка уже существует
        
        try:
            await conn.execute(
                "ALTER TABLE raffles ADD COLUMN IF NOT EXISTS min_referrals INT DEFAULT 0;"
            )
        except Exception:
            pass
        
        try:
            await conn.execute(
                "ALTER TABLE raffles ADD COLUMN IF NOT EXISTS max_referrals INT DEFAULT NULL;"
            )
        except Exception:
            pass
        
        try:
            await conn.execute(
                "ALTER TABLE raffles ADD COLUMN IF NOT EXISTS backup_winners_count INT DEFAULT 0;"
            )
        except Exception:
            pass
        
        try:
            await conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE;"
            )
        except Exception:
            pass
        
        try:
            await conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT NOW();"
            )
        except Exception:
            pass


def gen_ref_code() -> str:
    return secrets.token_hex(4)  # 8 hex chars


# =========================================
# FSM States для создания розыгрыша
# =========================================
class CreateRaffleStates(StatesGroup):
    waiting_for_description = State()
    waiting_for_start_time = State()
    waiting_for_end_time = State()
    waiting_for_channels = State()


class EditRaffleStates(StatesGroup):
    waiting_for_field = State()
    waiting_for_description = State()
    waiting_for_start_time = State()
    waiting_for_end_time = State()
    waiting_for_channels_add = State()
    waiting_for_channels_remove = State()


class MassNotificationStates(StatesGroup):
    waiting_for_recipient_type = State()
    waiting_for_message = State()


class UserBanStates(StatesGroup):
    waiting_for_user_id = State()
    waiting_for_reason = State()


class TemplateStates(StatesGroup):
    waiting_for_template_name = State()
    waiting_for_template_description = State()


# =========================================
# Core DB operations
# =========================================
async def create_user_if_not_exists(pool: asyncpg.pool.Pool, user: types.User, ref_code: Optional[str] = None):
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT user_id FROM users WHERE user_id = $1", user.id)
        if row:
            # Пользователь уже существует - обновляем пригласившего, если он изменился
            if ref_code:
                inviter = await conn.fetchrow("SELECT user_id, current_raffle_id FROM users WHERE referral_code = $1", ref_code)
                if inviter and inviter["user_id"] != user.id:
                    # Если пригласивший в розыгрыше, устанавливаем приглашённому тот же розыгрыш
                    current_raffle_id = inviter["current_raffle_id"]
                    # Обновляем current_raffle_id только если пригласивший в розыгрыше (не None)
                    # Или если у пользователя еще нет розыгрыша
                    if current_raffle_id is not None:
                        await conn.execute(
                            "UPDATE users SET invited_by = $1, current_raffle_id = $2 WHERE user_id = $3",
                            inviter["user_id"], current_raffle_id, user.id
                        )
                    else:
                        # Если пригласивший не в розыгрыше, только обновляем invited_by
                        await conn.execute(
                            "UPDATE users SET invited_by = $1 WHERE user_id = $2",
                            inviter["user_id"], user.id
                        )
            return
        invited_by = None
        current_raffle_id = None
        if ref_code:
            inviter = await conn.fetchrow("SELECT user_id, current_raffle_id FROM users WHERE referral_code = $1", ref_code)
            if inviter and inviter["user_id"] != user.id:
                invited_by = inviter["user_id"]
                # Если пригласивший в розыгрыше, устанавливаем приглашённому тот же розыгрыш
                current_raffle_id = inviter["current_raffle_id"]
        code = gen_ref_code()
        await conn.execute(
            "INSERT INTO users(user_id, invited_by, referral_code, username, current_raffle_id) VALUES ($1, $2, $3, $4, $5)",
            user.id, invited_by, code, user.username or "", current_raffle_id
        )


async def find_user_by_ref(pool: asyncpg.pool.Pool, ref_code: str) -> Optional[int]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT user_id FROM users WHERE referral_code = $1", ref_code)
        return row["user_id"] if row else None


async def check_user_subscribed_to_raffle_channels(pool: asyncpg.pool.Pool, user_id: int, raffle_id: int) -> bool:
    """Проверяет, подписан ли пользователь на все каналы розыгрыша"""
    async with pool.acquire() as conn:
        channels = await conn.fetch(
            "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
            raffle_id
        )
        if not channels:
            return True  # Если нет каналов, считаем подписанным
        
        for channel_row in channels:
            channel = channel_row["channel_username"]
            try:
                member = await bot.get_chat_member(channel, user_id)
                if member.status not in ("member", "administrator", "creator"):
                    return False
            except Exception:
                return False  # Если ошибка, считаем что не подписан
        return True


async def set_user_subscribed(pool: asyncpg.pool.Pool, user_id: int, raffle_id: Optional[int] = None) -> Tuple[Optional[int], Optional[int]]:
    """
    Пометить пользователя как подписанного.
    Если у него есть invited_by и inviter уже подписан -> увеличить confirmed_referrals у inviter
    и при confirmed_referrals >=1 выставить is_participant=TRUE для inviter.
    Возвращает (credited_inviter_id, new_participant_id):
    - credited_inviter_id: если давали очко рефереру, иначе None
    - new_participant_id: если кто-то стал новым участником (is_participant изменился с FALSE на TRUE), иначе None
    """
    async with pool.acquire() as conn:
        # Получаем текущий розыгрыш пользователя или указанный
        user_row = await conn.fetchrow("SELECT is_subscribed, invited_by, current_raffle_id FROM users WHERE user_id = $1", user_id)
        if not user_row:
            return None, None
        
        current_raffle_id = raffle_id or user_row["current_raffle_id"]
        if not current_raffle_id:
            # Если нет розыгрыша, используем старую логику
            current_raffle_id = None
        
        # Проверяем подписку на каналы розыгрыша, если есть розыгрыш
        if current_raffle_id:
            if not await check_user_subscribed_to_raffle_channels(pool, user_id, current_raffle_id):
                return None, None  # Не подписан на все каналы
        
        if user_row["is_subscribed"]:
            return None, None  # уже помечен
        
        # Пометить подписанным и установить розыгрыш
        if current_raffle_id:
            await conn.execute(
                "UPDATE users SET is_subscribed = TRUE, current_raffle_id = $1 WHERE user_id = $2",
                current_raffle_id, user_id
            )
        else:
            await conn.execute("UPDATE users SET is_subscribed = TRUE WHERE user_id = $1", user_id)

        invited_by = user_row["invited_by"]
        new_participant_id = None
        if invited_by:
            # Проверяем, что пригласивший в том же розыгрыше
            inviter_row = await conn.fetchrow(
                "SELECT is_subscribed, confirmed_referrals, is_participant, current_raffle_id FROM users WHERE user_id = $1",
                invited_by
            )
            if inviter_row:
                # Проверяем, что пригласивший подписан И оба в одном розыгрыше (или оба без розыгрыша)
                if inviter_row["is_subscribed"]:
                    # Проверяем, что оба в одном розыгрыше (или оба без розыгрыша)
                    # Учитываем случай, когда оба в None (старая логика без розыгрышей)
                    inviter_raffle_id = inviter_row["current_raffle_id"]
                    if (inviter_raffle_id == current_raffle_id or 
                        (inviter_raffle_id is None and current_raffle_id is None)):
                        was_participant = inviter_row["is_participant"]
                        new_count = inviter_row["confirmed_referrals"] + 1
                        await conn.execute("UPDATE users SET confirmed_referrals = $1 WHERE user_id = $2", new_count, invited_by)
                        if new_count >= 1 and not was_participant:
                            # Стал участником впервые
                            await conn.execute("UPDATE users SET is_participant = TRUE WHERE user_id = $1", invited_by)
                            new_participant_id = invited_by
                        return invited_by, new_participant_id
                    
            # Также проверяем обратную ситуацию: если есть пользователи, которых пригласил текущий пользователь
            # и они уже подписаны, то нужно засчитать рефералы пригласившему
            invited_users = await conn.fetch(
                "SELECT user_id, current_raffle_id FROM users WHERE invited_by = $1 AND is_subscribed = TRUE",
                user_id
            )
            for invited_user in invited_users:
                invited_user_raffle_id = invited_user["current_raffle_id"]
                if (invited_user_raffle_id == current_raffle_id or 
                    (invited_user_raffle_id is None and current_raffle_id is None)):
                    # Приглашённый уже был подписан, а пригласивший подписался сейчас
                    # Засчитываем реферал пригласившему (текущему пользователю)
                    # Но нужно учесть, что мы уже проверили выше, и это только для обратной ситуации
                    inviter_current = await conn.fetchrow(
                        "SELECT confirmed_referrals, is_participant FROM users WHERE user_id = $1",
                        user_id
                    )
                    if inviter_current:
                        was_participant = inviter_current["is_participant"]
                        new_count = inviter_current["confirmed_referrals"] + 1
                        await conn.execute("UPDATE users SET confirmed_referrals = $1 WHERE user_id = $2", new_count, user_id)
                        if new_count >= 1 and not was_participant:
                            await conn.execute("UPDATE users SET is_participant = TRUE WHERE user_id = $1", user_id)
                            new_participant_id = user_id
                        # Возвращаем user_id как credited_inviter_id для обратной ситуации
                        return user_id, new_participant_id
                        
    return None, None


async def get_ref_info(pool: asyncpg.pool.Pool, user_id: int) -> Optional[Tuple[str, int, bool, bool]]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT referral_code, confirmed_referrals, is_subscribed, is_participant FROM users WHERE user_id = $1",
            user_id
        )
        if not row:
            return None
        return row["referral_code"], row["confirmed_referrals"], row["is_subscribed"], row["is_participant"]


async def get_participants(pool: asyncpg.pool.Pool, raffle_id: Optional[int] = None) -> List[Tuple[int, int]]:
    """
    Возвращает список (user_id, weight) где is_participant=TRUE и is_subscribed=TRUE
    Если указан raffle_id, возвращает участников только этого розыгрыша
    """
    async with pool.acquire() as conn:
        if raffle_id:
            rows = await conn.fetch(
                "SELECT user_id, confirmed_referrals FROM users WHERE is_participant = TRUE AND is_subscribed = TRUE AND current_raffle_id = $1",
                raffle_id
            )
        else:
            rows = await conn.fetch("SELECT user_id, confirmed_referrals FROM users WHERE is_participant = TRUE AND is_subscribed = TRUE")
        return [(r["user_id"], r["confirmed_referrals"]) for r in rows]


async def get_all_participants_info(pool: asyncpg.pool.Pool, raffle_id: Optional[int] = None) -> List[dict]:
    """
    Возвращает список всех участников с подробной информацией.
    Участники: is_participant=TRUE и is_subscribed=TRUE
    Если указан raffle_id, возвращает участников только этого розыгрыша
    """
    async with pool.acquire() as conn:
        if raffle_id:
            rows = await conn.fetch(
                "SELECT user_id, username, confirmed_referrals, referral_code, is_subscribed, is_participant "
                "FROM users WHERE is_participant = TRUE AND is_subscribed = TRUE AND current_raffle_id = $1 "
                "ORDER BY confirmed_referrals DESC, user_id",
                raffle_id
            )
        else:
            rows = await conn.fetch(
                "SELECT user_id, username, confirmed_referrals, referral_code, is_subscribed, is_participant "
                "FROM users WHERE is_participant = TRUE AND is_subscribed = TRUE "
                "ORDER BY confirmed_referrals DESC, user_id"
            )
        return [
            {
                "user_id": r["user_id"],
                "username": r["username"] or "нет username",
                "confirmed_referrals": r["confirmed_referrals"],
                "referral_code": r["referral_code"],
                "is_subscribed": r["is_subscribed"],
                "is_participant": r["is_participant"],
            }
            for r in rows
        ]


# =========================================
# Raffle operations
# =========================================
async def create_raffle(pool: asyncpg.pool.Pool, admin_id: int, description: str, 
                        start_time: datetime, end_time: datetime, channels: List[str]) -> Tuple[int, str]:
    """
    Создает новый розыгрыш и обнуляет рефералы всех пользователей
    Возвращает (raffle_id, admin_link)
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Создаем розыгрыш
            raffle_link = secrets.token_urlsafe(16)  # Генерируем уникальную ссылку
            row = await conn.fetchrow(
                """
                INSERT INTO raffles (start_time, end_time, description, admin_link, created_by)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                start_time, end_time, description, raffle_link, admin_id
            )
            raffle_id = row["id"]
            
            # Добавляем каналы-условия
            for channel in channels:
                await conn.execute(
                    "INSERT INTO raffle_channels (raffle_id, channel_username) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                    raffle_id, channel
                )
            
            # Обнуляем рефералы и устанавливаем текущий розыгрыш для всех пользователей
            await conn.execute(
                "UPDATE users SET confirmed_referrals = 0, is_participant = FALSE, is_subscribed = FALSE, current_raffle_id = $1",
                raffle_id
            )
            
            return raffle_id, raffle_link


async def get_raffle_by_link(pool: asyncpg.pool.Pool, link: str) -> Optional[dict]:
    """Получает розыгрыш по ссылке"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, start_time, end_time, description, status FROM raffles WHERE admin_link = $1",
            link
        )
        if not row:
            return None
        
        # Получаем каналы для розыгрыша
        channels = await conn.fetch(
            "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
            row["id"]
        )
        
        return {
            "id": row["id"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "description": row["description"],
            "status": row["status"],
            "channels": [ch["channel_username"] for ch in channels]
        }


async def get_active_raffle(pool: asyncpg.pool.Pool) -> Optional[dict]:
    """Получает активный розыгрыш (текущее время между start_time и end_time)"""
    async with pool.acquire() as conn:
        now = datetime.now()
        row = await conn.fetchrow(
            "SELECT id, start_time, end_time, description, admin_link FROM raffles WHERE start_time <= $1 AND end_time >= $1 AND status = 'active' ORDER BY created_at DESC LIMIT 1",
            now
        )
        if not row:
            return None
        
        # Получаем каналы
        channels = await conn.fetch(
            "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
            row["id"]
        )
        
        return {
            "id": row["id"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "description": row["description"],
            "admin_link": row["admin_link"],
            "channels": [ch["channel_username"] for ch in channels]
        }


async def update_raffle_description(pool: asyncpg.pool.Pool, raffle_id: int, description: str) -> bool:
    """Обновляет описание розыгрыша"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE raffles SET description = $1 WHERE id = $2",
            description, raffle_id
        )
        return result != "UPDATE 0"


async def update_raffle_start_time(pool: asyncpg.pool.Pool, raffle_id: int, start_time: datetime, changed_by: int = None) -> bool:
    """Обновляет время начала розыгрыша"""
    async with pool.acquire() as conn:
        # Получаем старое значение для лога
        old_row = await conn.fetchrow("SELECT start_time FROM raffles WHERE id = $1", raffle_id)
        old_value = str(old_row["start_time"]) if old_row else None
        
        result = await conn.execute(
            "UPDATE raffles SET start_time = $1 WHERE id = $2",
            start_time, raffle_id
        )
        
        # Логируем изменение
        if changed_by and result != "UPDATE 0":
            await log_raffle_change(pool, raffle_id, changed_by, "start_time", old_value, str(start_time))
        
        return result != "UPDATE 0"


async def update_raffle_end_time(pool: asyncpg.pool.Pool, raffle_id: int, end_time: datetime, changed_by: int = None) -> bool:
    """Обновляет время окончания розыгрыша"""
    async with pool.acquire() as conn:
        # Получаем старое значение для лога
        old_row = await conn.fetchrow("SELECT end_time FROM raffles WHERE id = $1", raffle_id)
        old_value = str(old_row["end_time"]) if old_row else None
        
        result = await conn.execute(
            "UPDATE raffles SET end_time = $1 WHERE id = $2",
            end_time, raffle_id
        )
        
        # Логируем изменение
        if changed_by and result != "UPDATE 0":
            await log_raffle_change(pool, raffle_id, changed_by, "end_time", old_value, str(end_time))
        
        return result != "UPDATE 0"


async def add_raffle_channel(pool: asyncpg.pool.Pool, raffle_id: int, channel_username: str) -> bool:
    """Добавляет канал в розыгрыш"""
    async with pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO raffle_channels (raffle_id, channel_username) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                raffle_id, channel_username
            )
            return True
        except Exception:
            return False


async def remove_raffle_channel(pool: asyncpg.pool.Pool, raffle_id: int, channel_username: str) -> bool:
    """Удаляет канал из розыгрыша"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM raffle_channels WHERE raffle_id = $1 AND channel_username = $2",
            raffle_id, channel_username
        )
        return result != "DELETE 0"


async def log_raffle_change(pool: asyncpg.pool.Pool, raffle_id: int, changed_by: int, change_type: str, old_value: str = None, new_value: str = None):
    """Логирует изменение розыгрыша"""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO raffle_changes_log (raffle_id, changed_by, change_type, old_value, new_value) VALUES ($1, $2, $3, $4, $5)",
            raffle_id, changed_by, change_type, old_value, new_value
        )


async def get_raffle_changes_history(pool: asyncpg.pool.Pool, raffle_id: int) -> List[dict]:
    """Получает историю изменений розыгрыша"""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT changed_by, change_type, old_value, new_value, changed_at FROM raffle_changes_log WHERE raffle_id = $1 ORDER BY changed_at DESC",
            raffle_id
        )
        return [
            {
                "changed_by": r["changed_by"],
                "change_type": r["change_type"],
                "old_value": r["old_value"],
                "new_value": r["new_value"],
                "changed_at": r["changed_at"]
            }
            for r in rows
        ]


async def ban_user(pool: asyncpg.pool.Pool, user_id: int, banned_by: int, reason: str = None) -> bool:
    """Банит пользователя"""
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO banned_users (user_id, banned_by, reason) VALUES ($1, $2, $3) ON CONFLICT (user_id) DO UPDATE SET banned_by = $2, reason = $3, banned_at = NOW()",
                    user_id, banned_by, reason
                )
                await conn.execute("UPDATE users SET is_banned = TRUE WHERE user_id = $1", user_id)
                return True
        except Exception:
            return False


async def unban_user(pool: asyncpg.pool.Pool, user_id: int) -> bool:
    """Разбанивает пользователя"""
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute("DELETE FROM banned_users WHERE user_id = $1", user_id)
                await conn.execute("UPDATE users SET is_banned = FALSE WHERE user_id = $1", user_id)
                return True
        except Exception:
            return False


async def is_user_banned(pool: asyncpg.pool.Pool, user_id: int) -> bool:
    """Проверяет, забанен ли пользователь"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT is_banned FROM users WHERE user_id = $1", user_id)
        return row["is_banned"] if row else False


async def create_raffle_template(pool: asyncpg.pool.Pool, name: str, description: str, start_time_offset_hours: int, 
                                 duration_hours: int, channels: List[str], created_by: int, min_referrals: int = 0, 
                                 max_referrals: int = None) -> int:
    """Создает шаблон розыгрыша"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO raffle_templates (name, description, start_time_offset_hours, duration_hours, channels, created_by, min_referrals, max_referrals) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
            name, description, start_time_offset_hours, duration_hours, channels, created_by, min_referrals, max_referrals
        )
        return row["id"]


async def get_raffle_templates(pool: asyncpg.pool.Pool, created_by: int = None) -> List[dict]:
    """Получает шаблоны розыгрышей"""
    async with pool.acquire() as conn:
        if created_by:
            rows = await conn.fetch(
                "SELECT id, name, description, start_time_offset_hours, duration_hours, channels, min_referrals, max_referrals FROM raffle_templates WHERE created_by = $1 ORDER BY created_at DESC",
                created_by
            )
        else:
            rows = await conn.fetch(
                "SELECT id, name, description, start_time_offset_hours, duration_hours, channels, min_referrals, max_referrals FROM raffle_templates ORDER BY created_at DESC"
            )
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "description": r["description"],
                "start_time_offset_hours": r["start_time_offset_hours"],
                "duration_hours": r["duration_hours"],
                "channels": r["channels"],
                "min_referrals": r["min_referrals"],
                "max_referrals": r["max_referrals"]
            }
            for r in rows
        ]


async def export_participants_to_csv(pool: asyncpg.pool.Pool, raffle_id: int = None) -> str:
    """Экспортирует участников в CSV формат, возвращает содержимое CSV как строку"""
    async with pool.acquire() as conn:
        if raffle_id:
            rows = await conn.fetch(
                "SELECT user_id, username, confirmed_referrals, referral_code, is_subscribed, is_participant, created_at FROM users WHERE current_raffle_id = $1 AND is_participant = TRUE ORDER BY confirmed_referrals DESC",
                raffle_id
            )
        else:
            rows = await conn.fetch(
                "SELECT user_id, username, confirmed_referrals, referral_code, is_subscribed, is_participant, created_at FROM users WHERE is_participant = TRUE ORDER BY confirmed_referrals DESC"
            )
    
    # Создаем CSV с правильной обработкой данных
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL, lineterminator='\n')
    
    # Заголовок
    writer.writerow(["User ID", "Username", "Confirmed Referrals", "Referral Code", "Is Subscribed", "Is Participant", "Created At"])
    
    # Если нет данных, возвращаем только заголовок
    if not rows:
        result = output.getvalue()
        output.close()
        return result
    
    # Данные
    for row in rows:
        try:
            # Обработка даты
            if row["created_at"]:
                if isinstance(row["created_at"], datetime):
                    created_at_str = row["created_at"].strftime('%Y-%m-%d %H:%M:%S')
                else:
                    created_at_str = str(row["created_at"])
            else:
                created_at_str = "N/A"
        except Exception:
            created_at_str = "N/A"
        
        # Обработка булевых значений для лучшей читаемости
        is_subscribed_str = "Да" if row["is_subscribed"] else "Нет"
        is_participant_str = "Да" if row["is_participant"] else "Нет"
        
        writer.writerow([
            row["user_id"],
            row["username"] or "N/A",
            row["confirmed_referrals"],
            row["referral_code"] or "N/A",
            is_subscribed_str,
            is_participant_str,
            created_at_str
        ])
    
    result = output.getvalue()
    output.close()
    return result


async def get_user_detailed_stats(pool: asyncpg.pool.Pool, user_id: int) -> Optional[dict]:
    """Получает детальную статистику по пользователю"""
    async with pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT user_id, username, confirmed_referrals, referral_code, is_subscribed, is_participant, created_at, invited_by, current_raffle_id, is_banned FROM users WHERE user_id = $1",
            user_id
        )
        if not user:
            return None
        
        # Получаем информацию о пригласившем
        inviter = None
        if user["invited_by"]:
            inviter = await conn.fetchrow("SELECT user_id, username FROM users WHERE user_id = $1", user["invited_by"])
        
        # Получаем всех приглашенных
        invited = await conn.fetch(
            "SELECT user_id, username, is_subscribed, confirmed_referrals, created_at FROM users WHERE invited_by = $1 ORDER BY created_at DESC",
            user_id
        )
        
        # Получаем все розыгрыши, в которых участвовал
        raffles_participated = await conn.fetch(
            "SELECT DISTINCT r.id, r.description, r.start_time, r.end_time, r.status FROM raffles r JOIN users u ON u.current_raffle_id = r.id WHERE u.user_id = $1",
            user_id
        )
        
        return {
            "user": user,
            "inviter": inviter,
            "invited": invited,
            "raffles_participated": raffles_participated
        }


async def send_mass_notification(pool: asyncpg.pool.Pool, raffle_id: int, message_text: str) -> Tuple[int, int]:
    """Отправляет массовое уведомление всем участникам розыгрыша. Возвращает (успешно, ошибок)"""
    async with pool.acquire() as conn:
        participants = await conn.fetch(
            "SELECT user_id FROM users WHERE current_raffle_id = $1 AND is_participant = TRUE AND is_subscribed = TRUE AND is_banned = FALSE",
            raffle_id
        )
    
    success_count = 0
    failed_count = 0
    
    for participant in participants:
        try:
            await bot.send_message(participant["user_id"], message_text, parse_mode="HTML")
            success_count += 1
        except Exception:
            failed_count += 1
    
    return success_count, failed_count


async def send_mass_notification_to_all_users(pool: asyncpg.pool.Pool, message_text: str) -> Tuple[int, int]:
    """Отправляет массовое уведомление всем пользователям бота (кто когда-либо запускал бота). Возвращает (успешно, ошибок)"""
    async with pool.acquire() as conn:
        all_users = await conn.fetch(
            "SELECT user_id FROM users WHERE is_banned = FALSE"
        )
    
    success_count = 0
    failed_count = 0
    
    for user in all_users:
        try:
            await bot.send_message(user["user_id"], message_text, parse_mode="HTML")
            success_count += 1
        except Exception:
            failed_count += 1
    
    return success_count, failed_count


async def check_all_subscriptions(pool: asyncpg.pool.Pool) -> Tuple[int, int]:
    """Проверяет подписки всех участников активного розыгрыша. Возвращает (проверено, отписавшихся)"""
    active_raffle = await get_active_raffle(pool)
    if not active_raffle:
        return 0, 0
    
    async with pool.acquire() as conn:
        participants = await conn.fetch(
            "SELECT user_id FROM users WHERE current_raffle_id = $1 AND is_subscribed = TRUE AND is_participant = TRUE",
            active_raffle["id"]
        )
    
    checked = 0
    unsubscribed = 0
    
    for participant in participants:
        checked += 1
        is_subscribed = await check_user_subscribed_to_raffle_channels(pool, participant["user_id"], active_raffle["id"])
        
        if not is_subscribed:
            unsubscribed += 1
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET is_subscribed = FALSE, is_participant = FALSE WHERE user_id = $1",
                    participant["user_id"]
                )
    
    return checked, unsubscribed


async def get_all_raffles(pool: asyncpg.pool.Pool) -> List[dict]:
    """Получает все розыгрыши"""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, start_time, end_time, description, admin_link, status, created_at FROM raffles ORDER BY created_at DESC"
        )
        return [
            {
                "id": r["id"],
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "description": r["description"],
                "admin_link": r["admin_link"],
                "status": r["status"],
                "created_at": r["created_at"]
            }
            for r in rows
        ]


async def get_raffle_statistics(pool: asyncpg.pool.Pool) -> dict:
    """
    Получает статистику по всем розыгрышам
    """
    async with pool.acquire() as conn:
        # Общая статистика
        total_raffles = await conn.fetchrow("SELECT COUNT(*) as count FROM raffles")
        active_raffles = await conn.fetchrow("SELECT COUNT(*) as count FROM raffles WHERE status = 'active'")
        completed_raffles = await conn.fetchrow("SELECT COUNT(*) as count FROM raffles WHERE status = 'completed'")
        
        # Статистика по каждому розыгрышу
        raffles_info = await conn.fetch(
            """
            SELECT 
                r.id, 
                r.description, 
                r.start_time, 
                r.end_time, 
                r.status,
                (SELECT COUNT(*) FROM users WHERE current_raffle_id = r.id AND is_subscribed = TRUE) as participants_count,
                (SELECT COUNT(*) FROM users WHERE current_raffle_id = r.id AND is_participant = TRUE) as active_participants,
                COALESCE((SELECT SUM(confirmed_referrals) FROM users WHERE current_raffle_id = r.id), 0) as total_refs
            FROM raffles r
            ORDER BY r.created_at DESC
            """
        )
        
        return {
            "total": total_raffles["count"] if total_raffles else 0,
            "active": active_raffles["count"] if active_raffles else 0,
            "completed": completed_raffles["count"] if completed_raffles else 0,
            "raffles": [
                {
                    "id": r["id"],
                    "description": r["description"],
                    "start_time": r["start_time"],
                    "end_time": r["end_time"],
                    "status": r["status"],
                    "participants_count": r["participants_count"] or 0,
                    "active_participants": r["active_participants"] or 0,
                    "total_refs": int(r["total_refs"]) if r["total_refs"] else 0
                }
                for r in raffles_info
            ]
        }


async def complete_raffle(pool: asyncpg.pool.Pool, raffle_id: int, notifications_sent: bool = False) -> bool:
    """Завершает розыгрыш (меняет статус на 'completed')"""
    async with pool.acquire() as conn:
        # Проверяем, существует ли розыгрыш
        row = await conn.fetchrow("SELECT id, status FROM raffles WHERE id = $1", raffle_id)
        if not row:
            return False
        
        # Обновляем статус и флаг отправки уведомлений
        await conn.execute(
            "UPDATE raffles SET status = 'completed', end_notifications_sent = $1 WHERE id = $2",
            notifications_sent, raffle_id
        )
        return True


async def reset_all_users_data(pool: asyncpg.pool.Pool) -> int:
    """Очищает данные всех пользователей (для тестирования)"""
    async with pool.acquire() as conn:
        # Обнуляем все данные участников
        result = await conn.execute(
            """
            UPDATE users SET 
                confirmed_referrals = 0,
                is_subscribed = FALSE,
                is_participant = FALSE,
                current_raffle_id = NULL,
                invited_by = NULL
            """
        )
        return int(result.split()[-1])


async def reset_raffle_users_data(pool: asyncpg.pool.Pool, raffle_id: int) -> int:
    """Очищает данные пользователей конкретного розыгрыша"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE users SET 
                confirmed_referrals = 0,
                is_subscribed = FALSE,
                is_participant = FALSE,
                current_raffle_id = NULL
            WHERE current_raffle_id = $1
            """,
            raffle_id
        )
        return int(result.split()[-1])


async def delete_all_users(pool: asyncpg.pool.Pool) -> int:
    """Удаляет всех пользователей из базы (для полной очистки)"""
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM users")
        return int(result.split()[-1])


# =========================================
# Notification helpers
# =========================================
async def notify_admin_new_participant(pool: asyncpg.pool.Pool, participant_id: int):
    """
    Отправить уведомление админу о новом участнике
    """
    if ADMIN_ID == 0:
        return  # Админ не настроен
    
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, username, confirmed_referrals, referral_code FROM users WHERE user_id = $1",
            participant_id
        )
        if not row:
            return
    
    username_display = f"@{row['username']}" if row['username'] else "без username"
    mention = f'<a href="tg://user?id={participant_id}">{participant_id}</a>'
    
    text = (
        f"🎉 <b>Новый участник розыгрыша!</b>\n\n"
        f"Участник: {mention} ({username_display})\n"
        f"Подтверждённых рефералов: {row['confirmed_referrals']}\n"
        f"Реферальный код: <code>{row['referral_code']}</code>"
    )
    
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка отправки уведомления админу: {e}")


async def notify_winner(winner_id: int):
    """
    Отправить уведомление победителю о победе в розыгрыше
    """
    text = (
        "🎉🎉🎉 <b>Поздравляем! Вы победили в розыгрыше Telegram Premium!</b> 🎉🎉🎉\n\n"
        "Ожидайте, пожалуйста, когда администратор свяжется с вами для вручения приза.\n\n"
        "Спасибо за участие! 🙏"
    )
    
    try:
        await bot.send_message(winner_id, text, parse_mode="HTML")
        return True
    except Exception as e:
        print(f"Ошибка отправки уведомления победителю {winner_id}: {e}")
        return False


async def notify_raffle_participants_ended(pool: asyncpg.pool.Pool, raffle_id: int, raffle_description: str, mark_sent: bool = True):
    """
    Отправить уведомление всем участникам о завершении розыгрыша
    """
    async with pool.acquire() as conn:
        # Получаем всех пользователей, которые участвовали в розыгрыше (подписанные)
        participants = await conn.fetch(
            "SELECT user_id FROM users WHERE current_raffle_id = $1 AND is_subscribed = TRUE",
            raffle_id
        )
    
    if not participants:
        if mark_sent:
            await complete_raffle(pool, raffle_id, notifications_sent=True)
        return 0, 0
    
    text = (
        f"🏁 <b>Розыгрыш завершён!</b>\n\n"
        f"{raffle_description}\n\n"
        f"Спасибо за участие! Результаты розыгрыша будут объявлены администратором.\n\n"
        f"Следите за обновлениями! 📢"
    )
    
    notified_count = 0
    failed_count = 0
    
    for participant in participants:
        try:
            await bot.send_message(participant["user_id"], text, parse_mode="HTML")
            notified_count += 1
        except Exception as e:
            print(f"Ошибка отправки уведомления участнику {participant['user_id']}: {e}")
            failed_count += 1
        # Небольшая задержка, чтобы не превысить лимиты Telegram API
        await asyncio.sleep(0.05)
    
    # Помечаем, что уведомления отправлены
    if mark_sent:
        await complete_raffle(pool, raffle_id, notifications_sent=True)
    
    return notified_count, failed_count


async def check_and_complete_expired_raffles(pool: asyncpg.pool.Pool):
    """
    Проверяет завершенные по времени розыгрыши и отправляет уведомления участникам
    """
    async with pool.acquire() as conn:
        now = datetime.now()
        # Находим активные розыгрыши, которые завершились, но уведомления еще не отправлены
        expired_raffles = await conn.fetch(
            """
            SELECT id, description, end_time 
            FROM raffles 
            WHERE status = 'active' 
            AND end_time <= $1 
            AND (end_notifications_sent IS NULL OR end_notifications_sent = FALSE)
            """,
            now
        )
    
    for raffle in expired_raffles:
        # Отправляем уведомления (функция сама завершит розыгрыш и пометит, что уведомления отправлены)
        notified_count, failed_count = await notify_raffle_participants_ended(
            pool, raffle["id"], raffle["description"], mark_sent=True
        )
        # Завершаем розыгрыш (если еще не завершен)
        await complete_raffle(pool, raffle["id"], notifications_sent=True)
        print(f"Автоматически завершен розыгрыш {raffle['id']} и отправлены уведомления участникам (успешно: {notified_count}, ошибок: {failed_count})")


async def raffle_checker_task():
    """
    Фоновая задача для проверки завершенных розыгрышей
    """
    global pool
    # Ждем инициализации pool
    while pool is None:
        await asyncio.sleep(1)
    
    while True:
        try:
            if pool is not None:
                await check_and_complete_expired_raffles(pool)
        except Exception as e:
            print(f"Ошибка в задаче проверки розыгрышей: {e}")
        # Проверяем каждые 5 минут
        await asyncio.sleep(300)


async def subscription_checker_task():
    """
    Фоновая задача для автоматической проверки подписок участников
    """
    global pool
    # Ждем инициализации pool
    while pool is None:
        await asyncio.sleep(1)
    
    while True:
        try:
            if pool is not None:
                checked, unsubscribed = await check_all_subscriptions(pool)
                if unsubscribed > 0:
                    print(f"Автоматическая проверка подписок: проверено {checked}, отписавшихся {unsubscribed}")
        except Exception as e:
            print(f"Ошибка в задаче проверки подписок: {e}")
        # Проверяем каждые 30 минут
        await asyncio.sleep(1800)


# =========================================
# Keyboard helpers
# =========================================
def get_user_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура для обычных пользователей"""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Проверить подписку")],
            [KeyboardButton(text="Моя реф-ссылка")],
            [KeyboardButton(text="Статус участия")],
            [KeyboardButton(text="👥 Участники розыгрыша"), KeyboardButton(text="📢 Перейти в канал")],
        ],
        resize_keyboard=True,
        persistent=True
    )


def get_admin_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура для админа (включает все команды пользователя + админские)"""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Проверить подписку")],
            [KeyboardButton(text="Моя реф-ссылка"), KeyboardButton(text="Статус участия")],
            [KeyboardButton(text="📢 Перейти в канал")],
            [KeyboardButton(text="➕ Создать розыгрыш"), KeyboardButton(text="📊 Активный розыгрыш")],
            [KeyboardButton(text="✏️ Редактировать розыгрыш"), KeyboardButton(text="📋 Список участников")],
            [KeyboardButton(text="🎲 Выбрать победителей"), KeyboardButton(text="📈 Статистика")],
            [KeyboardButton(text="📤 Экспорт данных"), KeyboardButton(text="📢 Массовое уведомление")],
            [KeyboardButton(text="👤 Статистика пользователя"), KeyboardButton(text="🚫 Бан/разбан")],
            [KeyboardButton(text="📋 Шаблоны"), KeyboardButton(text="🔄 Проверка подписок")],
            [KeyboardButton(text="🏁 Завершить розыгрыш"), KeyboardButton(text="🧹 Очистить данные")],
        ],
        resize_keyboard=True,
        persistent=True
    )


def get_keyboard_for_user(user_id: int) -> ReplyKeyboardMarkup:
    """Возвращает клавиатуру в зависимости от роли пользователя"""
    if user_id == ADMIN_ID:
        return get_admin_keyboard()
    return get_user_keyboard()


# =========================================
# Bot handlers
# =========================================
pool: asyncpg.pool.Pool = None  # will be set in main()

@dp.message(CommandStart())
async def cmd_start(msg: types.Message, state: FSMContext):
    """
    /start [refcode] или /start raffle_<link>
    """
    global pool
    args = msg.text.split()
    param = args[1] if len(args) > 1 else None
    
    # Проверяем, это ссылка на розыгрыш или реферальный код
    raffle = None
    ref_code = None
    
    if param:
        if param.startswith("raffle_"):
            # Это ссылка на розыгрыш
            raffle_link = param[7:]  # Убираем префикс "raffle_"
            raffle = await get_raffle_by_link(pool, raffle_link)
            if raffle:
                # Устанавливаем пользователю текущий розыгрыш
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE users SET current_raffle_id = $1, confirmed_referrals = 0, is_participant = FALSE, is_subscribed = FALSE WHERE user_id = $2",
                        raffle["id"], msg.from_user.id
                    )
        else:
            # Это реферальный код
            ref_code = param
    
    await create_user_if_not_exists(pool, msg.from_user, ref_code)

    kb = get_keyboard_for_user(msg.from_user.id)
    
    # Если это розыгрыш, показываем информацию о нем
    if raffle:
        channels_list = "\n".join([f"🔗 {ch}" for ch in raffle["channels"]])
        channels_count = len(raffle["channels"])
        
        await msg.answer(
            f"🎉 <b>Добро пожаловать в розыгрыш!</b>\n\n"
            f"📋 <b>О РОЗЫГРЫШЕ</b>\n\n"
            f"{raffle['description']}\n\n"
            f"⏰ <b>Время проведения:</b>\n"
            f"• Начало: {raffle['start_time'].strftime('%d.%m.%Y в %H:%M')}\n"
            f"• Окончание: {raffle['end_time'].strftime('%d.%m.%Y в %H:%M')}\n\n"
            f"📜 <b>ПРАВИЛА УЧАСТИЯ</b>\n\n"
            f"<b>1️⃣ Подписка на каналы</b>\n"
            f"Для участия необходимо подписаться на все указанные каналы:\n"
            f"{channels_list}\n\n"
            f"<b>2️⃣ Приглашение друзей</b>\n"
            f"Чтобы стать участником розыгрыша, нужно пригласить хотя бы одного друга, который также подпишется на все каналы.\n\n"
            f"<b>3️⃣ Подтверждение участия</b>\n"
            f"Твой приглашённый друг станет участником только после того, как сам пригласит хотя бы одного подписавшегося друга.\n\n"
            f"<b>4️⃣ Шансы на победу</b>\n"
            f"Чем больше друзей ты пригласишь (и они подпишутся), тем выше твой шанс на победу! Каждый подтверждённый реферал увеличивает вес в розыгрыше.\n\n"
            f"💡 <b>КАК НАЧАТЬ</b>\n\n"
            f"1. Нажми кнопку «📢 Перейти в канал» и подпишись на все каналы\n"
            f"2. Нажми «Проверить подписку» для проверки\n"
            f"3. Используй кнопку «Моя реф-ссылка» для приглашения друзей\n"
            f"4. Следи за своим статусом через кнопку «Статус участия»\n\n"
            f"🎁 <b>Удачи в розыгрыше!</b>",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        # Обычное приветствие
        # Получаем активный розыгрыш, если есть
        active_raffle = await get_active_raffle(pool)
        if active_raffle:
            channels_list = "\n".join([f"🔗 {ch}" for ch in active_raffle["channels"]])
            bot_username = (await bot.get_me()).username
            raffle_link = f"https://t.me/{bot_username}?start=raffle_{active_raffle['admin_link']}"
            
            await msg.answer(
                f"👋 <b>Привет! Добро пожаловать!</b>\n\n"
                f"🎉 <b>АКТИВНЫЙ РОЗЫГРЫШ</b>\n\n"
                f"{active_raffle['description']}\n\n"
                f"⏰ <b>Время проведения:</b>\n"
                f"• До: {active_raffle['end_time'].strftime('%d.%m.%Y в %H:%M')}\n\n"
                f"📜 <b>ПРАВИЛА УЧАСТИЯ</b>\n\n"
                f"<b>1️⃣ Подписка на каналы</b>\n"
                f"Подпишись на все необходимые каналы:\n"
                f"{channels_list}\n\n"
                f"<b>2️⃣ Приглашение друзей</b>\n"
                f"Пригласи друзей по своей реферальной ссылке. Они должны подписаться на все каналы, чтобы засчиталось твоё приглашение.\n\n"
                f"<b>3️⃣ Статус участника</b>\n"
                f"Ты станешь участником, когда пригласишь хотя бы одного подписавшегося друга. Чем больше рефералов, тем выше шанс на победу!\n\n"
                f"🚀 <b>БЫСТРЫЙ СТАРТ</b>\n\n"
                f"1. Нажми «📢 Перейти в канал» → подпишись на все каналы\n"
                f"2. Нажми «Проверить подписку» → проверь свой статус\n"
                f"3. Нажми «Моя реф-ссылка» → поделись с друзьями\n"
                f"4. Используй «Статус участия» → следи за прогрессом\n"
                f"5. Посмотри «👥 Участники розыгрыша» → увидь всех участников\n\n"
                f"💡 <b>Совет:</b> Чем больше друзей пригласишь, тем выше твои шансы на победу!\n\n"
                f"🎁 <b>Удачи в розыгрыше!</b>",
                reply_markup=kb,
                parse_mode="HTML"
            )
        else:
            # Приветствие без активного розыгрыша
            channel_link = f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}"
            await msg.answer(
                f"👋 <b>Привет! Добро пожаловать в бота розыгрышей!</b>\n\n"
                f"🤖 <b>ЧТО УМЕЕТ БОТ</b>\n\n"
                f"Этот бот помогает организовывать честные и прозрачные розыгрыши призов!\n\n"
                f"✨ <b>Основные возможности:</b>\n"
                f"• Участие в розыгрышах призов\n"
                f"• Приглашение друзей через реферальную систему\n"
                f"• Прозрачный процесс выбора победителей\n"
                f"• Отслеживание статуса участия в реальном времени\n"
                f"• Просмотр списка участников и их результатов\n\n"
                f"📜 <b>ПРАВИЛА УЧАСТИЯ</b>\n\n"
                f"<b>1️⃣ Подписка на каналы</b>\n"
                f"Участвовать могут только те, кто подписан <a href=\"{channel_link}\">на канал</a>. Подписка проверяется автоматически.\n\n"
                f"<b>2️⃣ Приглашение друзей</b>\n"
                f"Чтобы стать участником розыгрыша, нужно пригласить хотя бы одного друга, который также подпишется на канал.\n\n"
                f"<b>3️⃣ Реферальная система</b>\n"
                f"Каждый подтверждённый реферал (друг, который подписался) увеличивает твой шанс на победу. Чем больше друзей пригласишь, тем выше шанс выиграть!\n\n"
                f"<b>4️⃣ Прозрачность</b>\n"
                f"Все участники могут видеть список других участников и количество их рефералов. Розыгрыш проводится методом взвешенной случайной выборки.\n\n"
                f"🎮 <b>КАК ИСПОЛЬЗОВАТЬ</b>\n\n"
                f"<b>📢 Перейти в канал</b> — откроет список каналов для подписки\n"
                f"<b>Проверить подписку</b> — проверит твою подписку и статус участия\n"
                f"<b>Моя реф-ссылка</b> — покажет твою уникальную ссылку для приглашения друзей\n"
                f"<b>Статус участия</b> — покажет твою статистику (рефералы, статус и т.д.)\n"
                f"<b>👥 Участники розыгрыша</b> — покажет список всех участников и их рефералов\n\n"
                f"💡 <b>Сейчас активных розыгрышей нет, но скоро появятся новые!</b>\n\n"
                f"Следи за обновлениями и не пропусти следующий розыгрыш! 🎁",
                reply_markup=kb,
                parse_mode="HTML"
            )


async def handle_check_subscription(user: types.User, raffle_id: Optional[int] = None):
    """Обработка проверки подписки (используется и в callback, и в текстовой команде)"""
    global pool
    user_id = user.id
    # убедиться, что пользователь в базе
    await create_user_if_not_exists(pool, user)
    
    # Обновить username на случай, если он изменился
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET username = $1 WHERE user_id = $2",
            user.username or "", user_id
        )
    
    # Получаем активный розыгрыш или используем указанный
    if not raffle_id:
        raffle = await get_active_raffle(pool)
        raffle_id = raffle["id"] if raffle else None
    else:
        # Проверяем, что розыгрыш существует и активен
        async with pool.acquire() as conn:
            raffle_row = await conn.fetchrow("SELECT id FROM raffles WHERE id = $1", raffle_id)
            if not raffle_row:
                raffle_id = None
    
    # Если есть розыгрыш, проверяем подписку на все его каналы
    if raffle_id:
        if not await check_user_subscribed_to_raffle_channels(pool, user_id, raffle_id):
            async with pool.acquire() as conn:
                channels = await conn.fetch(
                    "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
                    raffle_id
                )
                channels_list = "\n".join([f"🔗 {ch['channel_username']}" for ch in channels])
                return (
                    f"❌ <b>Подписка не завершена</b>\n\n"
                    f"📋 <b>ТРЕБУЕТСЯ ПОДПИСКА</b>\n\n"
                    f"Для участия в розыгрыше необходимо подписаться на все каналы:\n\n"
                    f"{channels_list}\n\n"
                    f"💡 <b>Что делать:</b>\n"
                    f"1. Подпишись на все каналы выше\n"
                    f"2. Нажми кнопку «Проверить подписку» снова\n\n"
                    f"После подписки ты сможешь участвовать в розыгрыше!",
                    None
                )
    else:
        # Старая логика без розыгрыша
        try:
            member = await bot.get_chat_member(CHANNEL_USERNAME, user_id)
        except Exception:
            return "Ошибка проверки подписки — убедись, что бот админ в канале и CHANNEL_USERNAME указан верно.", None
        
        if member.status not in ("member", "administrator", "creator"):
            channel_link = f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}"
            return (
                f"❌ <b>Подписка не подтверждена</b>\n\n"
                f"📋 <b>ТРЕБУЕТСЯ ПОДПИСКА</b>\n\n"
                f"Для участия необходимо подписаться на канал:\n\n"
                f"🔗 <a href=\"{channel_link}\">{CHANNEL_USERNAME}</a>\n\n"
                f"💡 <b>Что делать:</b>\n"
                f"1. Перейди по ссылке выше и подпишись на канал\n"
                f"2. Вернись в бота и нажми «Проверить подписку» снова\n\n"
                f"После подписки ты сможешь участвовать в розыгрыше!",
                None
            )

    # Все проверки пройдены
    credited, new_participant = await set_user_subscribed(pool, user_id, raffle_id)
    
    text = (
        f"✅ <b>Подписка подтверждена!</b>\n\n"
        f"🎉 <b>ТЫ ПОДПИСАН НА ВСЕ КАНАЛЫ</b>\n\n"
    )
    
    if credited:
        text += (
            f"🎊 <b>Отлично!</b> Твоему пригласившему засчитан подтверждённый реферал.\n\n"
        )
    else:
        text += (
            f"💡 <b>Информация:</b> Если тебя пригласил кто-то, ему засчитается реферал, когда он сам подпишется на каналы и система увидит твою подписку.\n\n"
        )
    
    text += (
        f"\n📋 <b>ЧТО ДАЛЬШЕ?</b>\n\n"
        f"<b>1️⃣ Стань участником</b>\n"
        f"Чтобы стать участником розыгрыша, нужно пригласить хотя бы одного друга, который также подпишется на все каналы.\n\n"
        f"<b>2️⃣ Используй реферальную ссылку</b>\n"
        f"Нажми кнопку «Моя реф-ссылка» и поделись ссылкой с друзьями. Каждый подписавшийся друг увеличит твой шанс на победу!\n\n"
        f"<b>3️⃣ Следи за статусом</b>\n"
        f"Используй кнопку «Статус участия» для отслеживания своего прогресса и количества приглашённых друзей.\n\n"
        f"🎁 <b>Удачи в розыгрыше!</b>"
    )
    
    # Отправить уведомление админу, если появился новый участник
    if new_participant:
        await notify_admin_new_participant(pool, new_participant)
    
    return text, None


@dp.callback_query(lambda c: c.data == "check_sub")
async def cb_check_sub(call: types.CallbackQuery):
    text, _ = await handle_check_subscription(call.from_user)
    kb = get_keyboard_for_user(call.from_user.id)
    await call.message.answer(text, reply_markup=kb)
    await call.answer()


async def handle_my_ref(user: types.User):
    """Обработка запроса реферальной ссылки"""
    global pool
    await create_user_if_not_exists(pool, user)
    info = await get_ref_info(pool, user.id)
    if not info:
        return "❌ Не удалось получить ссылку — попробуй позже."
    
    ref_code, confirmed_refs, is_subscribed, is_participant = info
    bot_username = (await bot.get_me()).username
    link = f"https://t.me/{bot_username}?start={ref_code}"
    
    return (
        f"🔗 <b>ТВОЯ РЕФЕРАЛЬНАЯ ССЫЛКА</b>\n\n"
        f"<code>{link}</code>\n\n"
        f"📊 <b>ТВОЙ СТАТУС</b>\n\n"
        f"• Подписка на каналы: {'✅ Подписан' if is_subscribed else '❌ Не подписан'}\n"
        f"• Подтверждённых рефералов: <b>{confirmed_refs}</b>\n"
        f"• Участвуешь в розыгрыше: {'✅ Да' if is_participant else '❌ Нет'}\n\n"
        f"💡 <b>КАК ИСПОЛЬЗОВАТЬ</b>\n\n"
        f"<b>1. Поделись ссылкой</b>\n"
        f"Отправь эту ссылку своим друзьям в Telegram, социальных сетях или мессенджерах.\n\n"
        f"<b>2. Друзья должны:</b>\n"
        f"• Перейти по твоей ссылке\n"
        f"• Подписаться на все необходимые каналы\n"
        f"• Проверить подписку в боте\n\n"
        f"<b>3. Реферал засчитывается</b>\n"
        f"Когда твой друг подпишется на все каналы, ему засчитается реферал, и ты получишь +1 к своему счёту!\n\n"
        f"<b>4. Увеличь шансы на победу</b>\n"
        f"Чем больше подтверждённых рефералов, тем выше твой шанс выиграть приз! 🎁\n\n"
        f"{'⚠️ <b>Совет:</b> Сначала подпишись на каналы, чтобы стать участником!' if not is_subscribed else '🎯 Продолжай приглашать друзей для увеличения шансов!'}"
    )


async def handle_status(user: types.User):
    """Обработка запроса статуса"""
    global pool
    await create_user_if_not_exists(pool, user)
    info = await get_ref_info(pool, user.id)
    if not info:
        return "Не удалось получить статус."
    ref_code, confirmed_refs, is_subscribed, is_participant = info
    
    # Получаем дополнительную информацию о рефералах
    active_raffle = await get_active_raffle(pool)
    raffle_id = active_raffle["id"] if active_raffle else None
    
    async with pool.acquire() as conn:
        # Получаем информацию о пригласившем
        inviter_row = await conn.fetchrow(
            "SELECT user_id, username FROM users WHERE user_id = (SELECT invited_by FROM users WHERE user_id = $1)",
            user.id
        )
        
        # Получаем список приглашённых пользователей
        invited_users = await conn.fetch(
            "SELECT user_id, username, is_subscribed, current_raffle_id FROM users WHERE invited_by = $1",
            user.id
        )
    
    # Фильтруем приглашённых по текущему розыгрышу
    if raffle_id:
        invited_in_raffle = [u for u in invited_users if u["current_raffle_id"] == raffle_id]
        invited_subscribed = [u for u in invited_in_raffle if u["is_subscribed"]]
    else:
        invited_subscribed = [u for u in invited_users if u["is_subscribed"]]
    
    bot_username = (await bot.get_me()).username
    ref_link = f"https://t.me/{bot_username}?start={ref_code}"
    
    status_text = (
        f"📊 <b>ТВОЙ СТАТУС УЧАСТИЯ</b>\n\n"
        f"<b>📋 Основная информация:</b>\n"
        f"• Подписка на каналы: {'✅ Подписан' if is_subscribed else '❌ Не подписан'}\n"
        f"• Подтверждённых рефералов: <b>{confirmed_refs}</b>\n"
        f"• Участвуешь в розыгрыше: {'✅ Да' if is_participant else '❌ Нет'}\n\n"
    )
    
    if inviter_row:
        inviter_name = f"@{inviter_row['username']}" if inviter_row['username'] else f"ID: {inviter_row['user_id']}"
        status_text += (
            f"\n👤 <b>ПРИГЛАСИВШИЙ</b>\n\n"
            f"Тебя пригласил: {inviter_name}\n\n"
        )
    
    status_text += (
        f"\n🔗 <b>РЕФЕРАЛЬНАЯ ССЫЛКА</b>\n\n"
        f"<code>{ref_link}</code>\n\n"
    )
    
    if invited_users:
        status_text += (
            f"\n👥 <b>ПРИГЛАШЁННЫЕ ДРУЗЬЯ</b>\n\n"
            f"• Всего приглашено: <b>{len(invited_users)}</b>\n"
        )
        if raffle_id:
            status_text += f"• В текущем розыгрыше: <b>{len(invited_in_raffle)}</b>\n"
        status_text += (
            f"• Подписались на каналы: <b>{len(invited_subscribed)}</b>\n"
            f"• Подтверждено (засчитано): <b>{confirmed_refs}</b>\n\n"
        )
    else:
        status_text += (
            f"\n👥 <b>ПРИГЛАШЁННЫЕ ДРУЗЬЯ</b>\n\n"
            f"Пока никого не приглашено.\n"
            f"Используй свою реферальную ссылку для приглашения друзей!\n\n"
        )
    
    if not is_subscribed:
        status_text += (
            f"\n⚠️ <b>ВАЖНО</b>\n\n"
            f"Сначала подпишись на все необходимые каналы, чтобы начать участвовать!\n"
            f"Используй кнопку «Проверить подписку» для проверки.\n\n"
        )
    elif not is_participant:
        status_text += (
            f"\n🎯 <b>СТАНЬ УЧАСТНИКОМ</b>\n\n"
            f"Ты подписан на каналы, но ещё не стал участником розыгрыша.\n\n"
            f"<b>Чтобы стать участником:</b>\n"
            f"Пригласи хотя бы одного друга по своей реферальной ссылке, и он должен подписаться на все каналы.\n\n"
            f"<i>Подтверждённый реферал = пользователь, которого ты пригласил и который подписался на все каналы розыгрыша.</i>\n\n"
        )
    else:
        status_text += (
            f"\n🎉 <b>ТЫ УЧАСТНИК!</b>\n\n"
            f"Поздравляем! Ты участвуешь в розыгрыше.\n"
            f"Продолжай приглашать друзей, чтобы увеличить свои шансы на победу! 🎁\n\n"
        )
    
    return status_text


@dp.callback_query(lambda c: c.data == "my_ref")
async def cb_my_ref(call: types.CallbackQuery):
    text = await handle_my_ref(call.from_user)
    kb = get_keyboard_for_user(call.from_user.id)
    await call.message.answer(text, reply_markup=kb)
    await call.answer()


@dp.callback_query(lambda c: c.data == "status")
async def cb_status(call: types.CallbackQuery):
    text = await handle_status(call.from_user)
    kb = get_keyboard_for_user(call.from_user.id)
    await call.message.answer(text, reply_markup=kb)
    await call.answer()


# Обработчики текстовых команд (кнопки клавиатуры)
@dp.message(lambda m: m.text == "Проверить подписку")
async def cmd_check_sub_text(msg: types.Message):
    text, _ = await handle_check_subscription(msg.from_user)
    kb = get_keyboard_for_user(msg.from_user.id)
    await msg.answer(text, reply_markup=kb)


@dp.message(lambda m: m.text == "Моя реф-ссылка")
async def cmd_my_ref_text(msg: types.Message):
    text = await handle_my_ref(msg.from_user)
    kb = get_keyboard_for_user(msg.from_user.id)
    await msg.answer(text, reply_markup=kb)


@dp.message(lambda m: m.text == "Статус участия")
async def cmd_status_text(msg: types.Message):
    text = await handle_status(msg.from_user)
    kb = get_keyboard_for_user(msg.from_user.id)
    await msg.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.message(lambda m: m.text == "👥 Участники розыгрыша")
async def cmd_participants_list_user(msg: types.Message):
    """Показать список участников текущего розыгрыша для обычных пользователей"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    # Получаем активный розыгрыш
    active_raffle = await get_active_raffle(pool)
    if not active_raffle:
        await msg.answer(
            "❌ На данный момент нет активного розыгрыша.\n\n"
            "Когда будет запущен новый розыгрыш, здесь появится список участников.",
            reply_markup=kb
        )
        return
    
    participants_info = await get_all_participants_info(pool, active_raffle["id"])
    if not participants_info:
        await msg.answer(
            "📋 <b>Список участников розыгрыша</b>\n\n"
            "Пока нет участников.\n\n"
            "Участником становится тот, кто подписался на все каналы и пригласил хотя бы одного подписавшегося друга.",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return
    
    total = len(participants_info)
    total_refs = sum(p["confirmed_referrals"] for p in participants_info)
    avg_refs = round(total_refs / total, 2) if total > 0 else 0
    
    # Формируем список участников (анонимно, без user_id, но с рефералами)
    header = (
        f"👥 <b>СПИСОК УЧАСТНИКОВ РОЗЫГРЫША</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Всего участников: <b>{total}</b>\n"
        f"• Суммарно рефералов: <b>{total_refs}</b>\n"
        f"• Среднее рефералов: <b>{avg_refs}</b>\n\n"
        f"📋 <b>УЧАСТНИКИ</b>\n\n"
        f"<i>Участники отсортированы по количеству рефералов (от большего к меньшему).</i>\n\n"
    )
    
    text = header
    
    for idx, p in enumerate(participants_info, 1):
        # Показываем только рефералы, без user_id для приватности
        ref_count = p['confirmed_referrals']
        
        # Определяем позицию с эмодзи
        if idx == 1:
            position = "🥇"
        elif idx == 2:
            position = "🥈"
        elif idx == 3:
            position = "🥉"
        else:
            position = f"{idx}."
        
        line = f"{position} Рефералов: <b>{ref_count}</b>"
        if ref_count > 0:
            line += f" (вес: {ref_count})"
        line += "\n"
        
        # Если сообщение становится слишком длинным, отправляем текущее и начинаем новое
        if len(text) + len(line) > 4000:
            await msg.answer(text, reply_markup=kb, parse_mode="HTML")
            text = (
                f"📋 <b>СПИСОК УЧАСТНИКОВ (ПРОДОЛЖЕНИЕ)</b>\n\n"
            )
        
        text += line
    
    text += (
        f"\n\n"
        f"📊 <b>КАК ЭТО РАБОТАЕТ</b>\n"
        f"\n\n"
        f"<b>Взвешенная случайная выборка</b>\n"
        f"Розыгрыш проводится методом взвешенной случайной выборки. Это означает, что каждый участник имеет шанс на победу, пропорциональный количеству его рефералов.\n\n"
        f"<b>Пример:</b> Если у тебя 3 реферала, а у другого участника 1 реферал, то твой шанс на победу в 3 раза выше!\n\n"
        f"💡 <b>Чем больше друзей пригласишь, тем выше твои шансы на победу!</b>"
    )
    
    if text.strip() and text != header:
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.message(lambda m: m.text == "📢 Перейти в канал")
async def cmd_channel_link(msg: types.Message):
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    # Получаем активный розыгрыш
    active_raffle = await get_active_raffle(pool)
    if active_raffle and active_raffle["channels"]:
        channels_text = "\n".join([f"• <a href=\"https://t.me/{ch.lstrip('@')}\">{ch}</a>" for ch in active_raffle["channels"]])
        await msg.answer(
            f"📢 <b>Каналы для участия в розыгрыше:</b>\n\n"
            f"{channels_text}\n\n"
            "Подпишись на все каналы, чтобы участвовать!",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        channel_link = f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}"
        await msg.answer(
            f"📢 <b>Наш канал:</b>\n\n"
            f"<a href=\"{channel_link}\">{CHANNEL_USERNAME}</a>\n\n"
            "Подпишись на канал, чтобы участвовать в розыгрыше!",
            reply_markup=kb,
            parse_mode="HTML"
        )


# Админские команды через кнопки
@dp.message(lambda m: m.text == "📋 Список участников")
async def cmd_list_participants_button(msg: types.Message):
    # Перенаправляем на существующую функцию
    await cmd_list_participants(msg)


@dp.message(lambda m: m.text == "🎲 Выбрать победителей")
async def cmd_select_winners_button(msg: types.Message):
    # Перенаправляем на существующую функцию
    await cmd_select_winners(msg)


# Админ: выбрать победителей (доступ только админу)
@dp.message(lambda m: m.text and m.text.startswith("/select_winners"))
async def cmd_select_winners(msg: types.Message):
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    if msg.from_user.id != ADMIN_ID:
        await msg.reply("Доступ только для администратора.", reply_markup=kb)
        return

    # Получаем активный розыгрыш
    active_raffle = await get_active_raffle(pool)
    raffle_id = active_raffle["id"] if active_raffle else None
    
    participants = await get_participants(pool, raffle_id)  # list of (user_id, weight)
    if not participants:
        await msg.reply("Нет участников для выбора.", reply_markup=kb)
        return

    # Отфильтруем тех, у кого weight <= 0
    pool_weights = [(u, w) for (u, w) in participants if w and w > 0]
    if not pool_weights:
        await msg.reply("Нет участников с положительными весами.", reply_markup=kb)
        return

    k = min(WINNERS_COUNT, len(pool_weights))
    
    # Получаем детальную информацию об участниках для прозрачности
    participants_details = []
    async with pool.acquire() as conn:
        for user_id, weight in pool_weights:
            user_info = await conn.fetchrow(
                "SELECT username, confirmed_referrals FROM users WHERE user_id = $1",
                user_id
            )
            if user_info:
                participants_details.append({
                    "user_id": user_id,
                    "username": user_info["username"] or "без username",
                    "weight": weight,
                    "refs": user_info["confirmed_referrals"]
                })
    
    # Сортируем для показа (по убыванию веса)
    sorted_participants = sorted(participants_details, key=lambda x: x["weight"], reverse=True)
    
    # Показываем информацию об участниках и их весах перед выбором для прозрачности
    info_text = (
        f"🎲 <b>Процесс выбора победителей</b>\n\n"
        f"<b>Всего участников:</b> {len(pool_weights)}\n"
        f"<b>Будет выбрано победителей:</b> {k}\n\n"
        f"<b>Топ участников по рефералам (вес в розыгрыше):</b>\n"
    )
    
    # Показываем топ-15 участников по весам
    for idx, p in enumerate(sorted_participants[:15], 1):
        username_display = f"@{p['username']}" if p['username'] != "без username" else "без username"
        info_text += f"{idx}. {username_display}: <b>{p['weight']}</b> рефералов (вес: {p['weight']})\n"
    
    if len(sorted_participants) > 15:
        info_text += f"... и ещё {len(sorted_participants) - 15} участников\n"
    
    info_text += (
        f"\n<b>Метод выбора:</b> взвешенная случайная выборка\n"
        f"Каждый участник имеет шанс пропорциональный количеству его рефералов.\n"
        f"Чем больше рефералов → тем выше шанс на победу.\n\n"
        f"🎯 <b>Выбираю победителей...</b>"
    )
    await msg.answer(info_text, parse_mode="HTML", reply_markup=kb)
    
    # Выбираем победителей
    pw = pool_weights.copy()
    winners = []
    winners_details = []
    
    for _ in range(k):
        users_list = [x[0] for x in pw]
        ws = [x[1] for x in pw]
        chosen = random.choices(users_list, weights=ws, k=1)[0]
        winners.append(chosen)
        
        # Получаем детали победителя
        winner_detail = next((p for p in participants_details if p["user_id"] == chosen), None)
        if winner_detail:
            winners_details.append(winner_detail)
        
        pw = [x for x in pw if x[0] != chosen]

    # Формируем детальное сообщение с упоминаниями и информацией
    text = (
        f"🎉 <b>РЕЗУЛЬТАТЫ РОЗЫГРЫША</b>\n\n"
        f"Выбрано <b>{len(winners)}</b> победителя(ей) методом взвешенной случайной выборки:\n\n"
    )
    
    for idx, (uid, detail) in enumerate(zip(winners, winners_details), 1):
        username_display = f"@{detail['username']}" if detail['username'] != "без username" else f"ID: {uid}"
        mention = f'<a href="tg://user?id={uid}">{username_display}</a>'
        text += (
            f"{idx}. {mention}\n"
            f"   Рефералов: {detail['refs']} (вес в розыгрыше: {detail['weight']})\n\n"
        )
    
    text += (
        f"📊 <b>Прозрачность процесса:</b>\n"
        f"• Розыгрыш проводился методом взвешенной случайной выборки\n"
        f"• Всего участников: {len(pool_weights)}\n"
        f"• Шанс каждого участника был пропорционален количеству его рефералов\n"
        f"• Результаты случайны и справедливы\n\n"
        f"<i>💡 Любой участник мог проверить список участников и их рефералы через кнопку «👥 Участники розыгрыша»</i>"
    )
    
    await msg.answer(text, parse_mode="HTML", reply_markup=kb)
    
    # Отправляем уведомления победителям
    notified_count = 0
    failed_count = 0
    for winner_id in winners:
        if await notify_winner(winner_id):
            notified_count += 1
        else:
            failed_count += 1
    
    # Отправляем отчёт админу о статусе уведомлений
    status_text = f"\n📬 Уведомления отправлены:\n• Успешно: {notified_count}\n"
    if failed_count > 0:
        status_text += f"• Не удалось отправить: {failed_count}"
    await msg.answer(status_text, reply_markup=kb)


# Админ: просмотр списка участников
@dp.message(lambda m: m.text and m.text.startswith("/list_participants"))
async def cmd_list_participants(msg: types.Message):
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    if msg.from_user.id != ADMIN_ID:
        await msg.reply("Доступ только для администратора.", reply_markup=kb)
        return

    # Получаем активный розыгрыш
    active_raffle = await get_active_raffle(pool)
    raffle_id = active_raffle["id"] if active_raffle else None
    
    participants = await get_all_participants_info(pool, raffle_id)
    if not participants:
        await msg.reply("Нет участников.", reply_markup=kb)
        return

    total = len(participants)
    total_refs = sum(p["confirmed_referrals"] for p in participants)
    
    # Разбиваем на части, если участников много (Telegram ограничивает длину сообщения ~4096 символов)
    header = f"📋 Список участников (всего: {total}, суммарно рефералов: {total_refs}):\n\n"
    text = header
    
    for idx, p in enumerate(participants, 1):
        username_display = f"@{p['username']}" if p['username'] != "нет username" else "без username"
        mention = f'<a href="tg://user?id={p["user_id"]}">{p["user_id"]}</a>'
        line = f"{idx}. {mention} ({username_display})\n"
        line += f"   Рефералов: {p['confirmed_referrals']}, код: {p['referral_code']}\n"
        
        # Если сообщение становится слишком длинным, отправляем текущее и начинаем новое
        if len(text) + len(line) > 4000:
            await msg.answer(text, parse_mode="HTML", reply_markup=kb)
            text = header
        
        text += line
    
    if text.strip() and text != header:
        await msg.answer(text, parse_mode="HTML", reply_markup=kb)


# Админ: показать активный розыгрыш
@dp.message(lambda m: m.text == "📊 Активный розыгрыш" and m.from_user.id == ADMIN_ID)
async def cmd_show_active_raffle(msg: types.Message):
    """Показать информацию об активном розыгрыше"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    if not active_raffle:
        await msg.answer(
            "❌ На данный момент нет активного розыгрыша.\n\n"
            "Создай новый розыгрыш, используя кнопку «➕ Создать розыгрыш».",
            reply_markup=kb
        )
        return
    
    # Получаем статистику участников
    participants = await get_participants(pool, active_raffle["id"])
    participants_count = len(participants)
    
    # Формируем информацию о каналах
    channels_list = "\n".join([f"• {ch}" for ch in active_raffle["channels"]]) if active_raffle["channels"] else "• Нет каналов"
    
    # Формируем ссылку для участников
    bot_username = (await bot.get_me()).username
    user_link = f"https://t.me/{bot_username}?start=raffle_{active_raffle['admin_link']}"
    
    # Проверяем статус розыгрыша
    now = datetime.now()
    if now < active_raffle["start_time"]:
        status = f"⏳ Начнётся {active_raffle['start_time'].strftime('%d.%m.%Y в %H:%M')}"
    elif now > active_raffle["end_time"]:
        status = f"⏹️ Завершён {active_raffle['end_time'].strftime('%d.%m.%Y в %H:%M')}"
    else:
        status = f"✅ Активен (завершится {active_raffle['end_time'].strftime('%d.%m.%Y в %H:%M')})"
    
    await msg.answer(
        f"📊 <b>Информация об активном розыгрыше</b>\n\n"
        f"📝 <b>Описание:</b>\n{active_raffle['description']}\n\n"
        f"⏰ <b>Время проведения:</b>\n"
        f"• Начало: {active_raffle['start_time'].strftime('%d.%m.%Y %H:%M')}\n"
        f"• Окончание: {active_raffle['end_time'].strftime('%d.%m.%Y %H:%M')}\n\n"
        f"📢 <b>Каналы-условия:</b>\n{channels_list}\n\n"
        f"👥 <b>Участников:</b> {participants_count}\n\n"
        f"🔗 <b>Ссылка для участников:</b>\n"
        f"<code>{user_link}</code>\n\n"
        f"{status}",
        reply_markup=kb,
        parse_mode="HTML"
    )


# Админ: редактирование розыгрыша
@dp.message(lambda m: m.text == "✏️ Редактировать розыгрыш" and m.from_user.id == ADMIN_ID)
async def cmd_edit_raffle(msg: types.Message, state: FSMContext):
    """Начать процесс редактирования розыгрыша"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    if not active_raffle:
        await msg.answer(
            "❌ На данный момент нет активного розыгрыша.\n\n"
            "Для редактирования нужен активный розыгрыш.",
            reply_markup=kb
        )
        return
    
    # Показываем текущую информацию и кнопки выбора поля для редактирования
    channels_list = "\n".join([f"• {ch}" for ch in active_raffle["channels"]]) if active_raffle["channels"] else "• Нет каналов"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Описание", callback_data="edit_description")],
        [InlineKeyboardButton(text="⏰ Время начала", callback_data="edit_start_time")],
        [InlineKeyboardButton(text="⏰ Время окончания", callback_data="edit_end_time")],
        [InlineKeyboardButton(text="➕ Добавить канал", callback_data="edit_add_channel")],
        [InlineKeyboardButton(text="➖ Удалить канал", callback_data="edit_remove_channel")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="edit_cancel")]
    ])
    
    await msg.answer(
        f"✏️ <b>Редактирование розыгрыша</b>\n\n"
        f"<b>Текущая информация:</b>\n\n"
        f"📝 <b>Описание:</b>\n{active_raffle['description']}\n\n"
        f"⏰ <b>Время проведения:</b>\n"
        f"• Начало: {active_raffle['start_time'].strftime('%d.%m.%Y %H:%M')}\n"
        f"• Окончание: {active_raffle['end_time'].strftime('%d.%m.%Y %H:%M')}\n\n"
        f"📢 <b>Каналы-условия:</b>\n{channels_list}\n\n"
        f"<b>Что ты хочешь отредактировать?</b>",
        reply_markup=keyboard,
        parse_mode="HTML"
    )
    
    await state.set_state(EditRaffleStates.waiting_for_field)
    await state.update_data(raffle_id=active_raffle["id"])


@dp.callback_query(lambda c: c.data.startswith("edit_") and c.from_user.id == ADMIN_ID, EditRaffleStates.waiting_for_field)
async def cb_edit_raffle_field(call: types.CallbackQuery, state: FSMContext):
    """Обработка выбора поля для редактирования"""
    global pool
    
    if call.data == "edit_cancel":
        await call.message.edit_text("❌ Редактирование отменено.")
        await state.clear()
        await call.answer()
        return
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    if call.data == "edit_description":
        await call.message.edit_text(
            "📝 <b>Редактирование описания</b>\n\n"
            "Отправь новое описание розыгрыша:",
            parse_mode="HTML"
        )
        await state.set_state(EditRaffleStates.waiting_for_description)
        await call.answer()
    
    elif call.data == "edit_start_time":
        await call.message.edit_text(
            "⏰ <b>Редактирование времени начала</b>\n\n"
            "Отправь новое время начала в формате:\n"
            "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>\n\n"
            "Например: <code>25.12.2024 12:00</code>",
            parse_mode="HTML"
        )
        await state.set_state(EditRaffleStates.waiting_for_start_time)
        await call.answer()
    
    elif call.data == "edit_end_time":
        await call.message.edit_text(
            "⏰ <b>Редактирование времени окончания</b>\n\n"
            "Отправь новое время окончания в формате:\n"
            "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>\n\n"
            "Например: <code>31.12.2024 23:59</code>",
            parse_mode="HTML"
        )
        await state.set_state(EditRaffleStates.waiting_for_end_time)
        await call.answer()
    
    elif call.data == "edit_add_channel":
        # Получаем текущие каналы
        async with pool.acquire() as conn:
            channels = await conn.fetch(
                "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
                raffle_id
            )
            channels_list = [ch["channel_username"] for ch in channels]
        
        await call.message.edit_text(
            "➕ <b>Добавление канала</b>\n\n"
            "Отправь username канала (с @ или без):\n\n"
            f"<b>Текущие каналы:</b>\n" + "\n".join([f"• {ch}" for ch in channels_list]) if channels_list else "• Нет каналов",
            parse_mode="HTML"
        )
        await state.set_state(EditRaffleStates.waiting_for_channels_add)
        await call.answer()
    
    elif call.data == "edit_remove_channel":
        # Получаем текущие каналы
        async with pool.acquire() as conn:
            channels = await conn.fetch(
                "SELECT channel_username FROM raffle_channels WHERE raffle_id = $1",
                raffle_id
            )
            channels_list = [ch["channel_username"] for ch in channels]
        
        if not channels_list:
            await call.message.edit_text(
                "❌ Нет каналов для удаления.",
                parse_mode="HTML"
            )
            await state.clear()
            await call.answer()
            return
        
        # Создаем кнопки для выбора канала для удаления
        keyboard_buttons = []
        for ch in channels_list:
            keyboard_buttons.append([InlineKeyboardButton(text=f"❌ {ch}", callback_data=f"remove_ch_{ch}")])
        keyboard_buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="edit_cancel")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
        
        await call.message.edit_text(
            "➖ <b>Удаление канала</b>\n\n"
            "Выбери канал, который нужно удалить:",
            reply_markup=keyboard,
            parse_mode="HTML"
        )
        await state.set_state(EditRaffleStates.waiting_for_channels_remove)
        await call.answer()


@dp.message(EditRaffleStates.waiting_for_description, lambda m: m.from_user.id == ADMIN_ID)
async def process_edit_description(msg: types.Message, state: FSMContext):
    """Обработка нового описания"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    new_description = msg.text
    success = await update_raffle_description(pool, raffle_id, new_description)
    
    if success:
        await msg.answer(
            f"✅ <b>Описание розыгрыша обновлено!</b>\n\n"
            f"Новое описание:\n{new_description}",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        await msg.answer(
            "❌ Ошибка при обновлении описания.",
            reply_markup=kb
        )
    
    await state.clear()


@dp.message(EditRaffleStates.waiting_for_start_time, lambda m: m.from_user.id == ADMIN_ID)
async def process_edit_start_time(msg: types.Message, state: FSMContext):
    """Обработка нового времени начала"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    try:
        new_start_time = datetime.strptime(msg.text.strip(), "%d.%m.%Y %H:%M")
        success = await update_raffle_start_time(pool, raffle_id, new_start_time, msg.from_user.id)
        
        if success:
            await msg.answer(
                f"✅ <b>Время начала розыгрыша обновлено!</b>\n\n"
                f"Новое время начала: {new_start_time.strftime('%d.%m.%Y %H:%M')}",
                reply_markup=kb,
                parse_mode="HTML"
            )
        else:
            await msg.answer(
                "❌ Ошибка при обновлении времени начала.",
                reply_markup=kb
            )
    except ValueError:
        await msg.answer(
            "❌ Неверный формат даты.\n\n"
            "Используй формат: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>\n"
            "Например: <code>25.12.2024 12:00</code>",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return
    
    await state.clear()


@dp.message(EditRaffleStates.waiting_for_end_time, lambda m: m.from_user.id == ADMIN_ID)
async def process_edit_end_time(msg: types.Message, state: FSMContext):
    """Обработка нового времени окончания"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    try:
        new_end_time = datetime.strptime(msg.text.strip(), "%d.%m.%Y %H:%M")
        success = await update_raffle_end_time(pool, raffle_id, new_end_time, msg.from_user.id)
        
        if success:
            await msg.answer(
                f"✅ <b>Время окончания розыгрыша обновлено!</b>\n\n"
                f"Новое время окончания: {new_end_time.strftime('%d.%m.%Y %H:%M')}",
                reply_markup=kb,
                parse_mode="HTML"
            )
        else:
            await msg.answer(
                "❌ Ошибка при обновлении времени окончания.",
                reply_markup=kb
            )
    except ValueError:
        await msg.answer(
            "❌ Неверный формат даты.\n\n"
            "Используй формат: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>\n"
            "Например: <code>31.12.2024 23:59</code>",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return
    
    await state.clear()


@dp.message(EditRaffleStates.waiting_for_channels_add, lambda m: m.from_user.id == ADMIN_ID)
async def process_edit_add_channel(msg: types.Message, state: FSMContext):
    """Обработка добавления канала"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    channel = msg.text.strip()
    if not channel.startswith("@"):
        channel = "@" + channel
    
    success = await add_raffle_channel(pool, raffle_id, channel)
    
    if success:
        await msg.answer(
            f"✅ <b>Канал добавлен!</b>\n\n"
            f"Добавлен канал: {channel}",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        await msg.answer(
            f"❌ Ошибка при добавлении канала.\n\n"
            f"Возможно, канал {channel} уже существует в розыгрыше.",
            reply_markup=kb,
            parse_mode="HTML"
        )
    
    await state.clear()


@dp.callback_query(lambda c: c.data.startswith("remove_ch_") and c.from_user.id == ADMIN_ID, EditRaffleStates.waiting_for_channels_remove)
async def cb_remove_channel(call: types.CallbackQuery, state: FSMContext):
    """Обработка удаления канала"""
    global pool
    kb = get_keyboard_for_user(call.from_user.id)
    
    if call.data == "edit_cancel":
        await call.message.edit_text("❌ Редактирование отменено.")
        await state.clear()
        await call.answer()
        return
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    # Извлекаем имя канала из callback_data
    channel = call.data.replace("remove_ch_", "")
    
    success = await remove_raffle_channel(pool, raffle_id, channel)
    
    if success:
        await call.message.edit_text(
            f"✅ <b>Канал удалён!</b>\n\n"
            f"Удалён канал: {channel}",
            parse_mode="HTML"
        )
    else:
        await call.message.edit_text(
            f"❌ Ошибка при удалении канала.",
            parse_mode="HTML"
        )
    
    await call.answer()
    await state.clear()


# Админ: статистика всех розыгрышей
@dp.message(lambda m: m.text == "📈 Статистика" and m.from_user.id == ADMIN_ID)
async def cmd_raffles_statistics(msg: types.Message):
    """Показать статистику по всем розыгрышам"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    try:
        stats = await get_raffle_statistics(pool)
        
        # Общая статистика
        text = (
            f"📈 <b>Статистика всех розыгрышей</b>\n\n"
            f"<b>Общая статистика:</b>\n"
            f"• Всего розыгрышей: {stats['total']}\n"
            f"• Активных: {stats['active']}\n"
            f"• Завершённых: {stats['completed']}\n\n"
        )
        
        if not stats['raffles']:
            text += "Розыгрышей пока нет."
            await msg.answer(text, reply_markup=kb, parse_mode="HTML")
            return
        
        # Статистика по каждому розыгрышу
        text += f"<b>Детальная статистика:</b>\n\n"
        
        for idx, raffle in enumerate(stats['raffles'], 1):
            status_emoji = "✅" if raffle['status'] == 'active' else "🏁"
            status_text = "Активен" if raffle['status'] == 'active' else "Завершён"
            
            raffle_text = (
                f"{status_emoji} <b>Розыгрыш #{raffle['id']}</b> ({status_text})\n"
                f"📝 {raffle['description'][:50]}{'...' if len(raffle['description']) > 50 else ''}\n"
                f"⏰ {raffle['start_time'].strftime('%d.%m.%Y %H:%M')} - {raffle['end_time'].strftime('%d.%m.%Y %H:%M')}\n"
                f"👥 Участников: {raffle['participants_count']} (активных: {raffle['active_participants']})\n"
                f"🎯 Всего рефералов: {raffle['total_refs']}\n\n"
            )
            
            # Если сообщение становится слишком длинным, отправляем текущее и начинаем новое
            if len(text) + len(raffle_text) > 4000:
                await msg.answer(text, reply_markup=kb, parse_mode="HTML")
                text = f"<b>Продолжение статистики:</b>\n\n{raffle_text}"
            else:
                text += raffle_text
        
        await msg.answer(text, reply_markup=kb, parse_mode="HTML")
        
    except Exception as e:
        await msg.answer(
            f"❌ Ошибка при получении статистики: {e}\n\n"
            "Попробуй ещё раз или проверь логи.",
            reply_markup=kb
        )


# Админ: завершить розыгрыш
@dp.message(lambda m: m.text == "🏁 Завершить розыгрыш" and m.from_user.id == ADMIN_ID)
async def cmd_complete_raffle(msg: types.Message):
    """Завершить активный розыгрыш"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    if not active_raffle:
        await msg.answer(
            "❌ На данный момент нет активного розыгрыша.\n\n"
            "Нет активных розыгрышей для завершения.",
            reply_markup=kb
        )
        return
    
    # Получаем статистику перед завершением
    participants = await get_participants(pool, active_raffle["id"])
    participants_count = len(participants)
    participants_info = await get_all_participants_info(pool, active_raffle["id"])
    total_refs = sum(p["confirmed_referrals"] for p in participants_info) if participants_info else 0
    
    # Завершаем розыгрыш
    success = await complete_raffle(pool, active_raffle["id"], notifications_sent=False)
    
    if success:
        # Отправляем уведомления участникам
        await msg.answer(
            "⏳ Завершаю розыгрыш и отправляю уведомления участникам...",
            reply_markup=kb
        )
        
        notified_count, failed_count = await notify_raffle_participants_ended(
            pool, active_raffle["id"], active_raffle["description"], mark_sent=True
        )
        
        await msg.answer(
            f"✅ <b>Розыгрыш успешно завершён!</b>\n\n"
            f"📝 <b>Описание:</b>\n{active_raffle['description']}\n\n"
            f"⏰ <b>Время проведения:</b>\n"
            f"• Начало: {active_raffle['start_time'].strftime('%d.%m.%Y %H:%M')}\n"
            f"• Окончание: {active_raffle['end_time'].strftime('%d.%m.%Y %H:%M')}\n\n"
            f"📊 <b>Итоговая статистика:</b>\n"
            f"• Всего участников: {participants_count}\n"
            f"• Суммарно рефералов: {total_refs}\n\n"
            f"📬 <b>Уведомления отправлены:</b>\n"
            f"• Успешно: {notified_count}\n"
            + (f"• Не удалось отправить: {failed_count}\n" if failed_count > 0 else "") +
            f"\nРозыгрыш завершён. Новые участники больше не смогут присоединиться к этому розыгрышу.",
            reply_markup=kb,
            parse_mode="HTML"
        )
    else:
        await msg.answer(
            "❌ Ошибка при завершении розыгрыша.\n\n"
            "Попробуй ещё раз или проверь логи.",
            reply_markup=kb
        )


# Админ: очистка данных для тестирования
@dp.message(lambda m: m.text == "🧹 Очистить данные" and m.from_user.id == ADMIN_ID)
async def cmd_clear_data(msg: types.Message, state: FSMContext):
    """Начать процесс очистки данных"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    
    if active_raffle:
        # Показываем инлайн-кнопки для выбора типа очистки
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Очистить текущий розыгрыш", callback_data="clear_current_raffle")],
            [InlineKeyboardButton(text="Очистить все данные", callback_data="clear_all_data")],
            [InlineKeyboardButton(text="Удалить всех пользователей", callback_data="delete_all_users")],
            [InlineKeyboardButton(text="Отмена", callback_data="clear_cancel")]
        ])
        
        await msg.answer(
            f"🧹 <b>Очистка данных для тестирования</b>\n\n"
            f"Выбери тип очистки:\n\n"
            f"• <b>Очистить текущий розыгрыш</b> - сбросит данные участников активного розыгрыша\n"
            f"• <b>Очистить все данные</b> - сбросит данные всех пользователей (рефералы, подписки, статусы)\n"
            f"• <b>Удалить всех пользователей</b> - полностью удалит всех пользователей из базы\n\n"
            f"⚠️ <b>Внимание:</b> Действие необратимо!",
            reply_markup=keyboard,
            parse_mode="HTML"
        )
    else:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Очистить все данные", callback_data="clear_all_data")],
            [InlineKeyboardButton(text="Удалить всех пользователей", callback_data="delete_all_users")],
            [InlineKeyboardButton(text="Отмена", callback_data="clear_cancel")]
        ])
        
        await msg.answer(
            f"🧹 <b>Очистка данных для тестирования</b>\n\n"
            f"Нет активного розыгрыша.\n\n"
            f"• <b>Очистить все данные</b> - сбросит данные всех пользователей (рефералы, подписки, статусы)\n"
            f"• <b>Удалить всех пользователей</b> - полностью удалит всех пользователей из базы\n\n"
            f"⚠️ <b>Внимание:</b> Действие необратимо!",
            reply_markup=keyboard,
            parse_mode="HTML"
        )


@dp.callback_query(lambda c: c.data.startswith("clear_"))
async def cb_clear_data(call: types.CallbackQuery):
    """Обработка выбора типа очистки"""
    global pool
    kb = get_keyboard_for_user(call.from_user.id)
    
    if call.from_user.id != ADMIN_ID:
        await call.answer("Доступ только для администратора.", show_alert=True)
        return
    
    if call.data == "clear_cancel":
        await call.message.edit_text("Отмена очистки данных.")
        await call.answer()
        return
    
    try:
        if call.data == "clear_current_raffle":
            active_raffle = await get_active_raffle(pool)
            if not active_raffle:
                await call.message.edit_text("❌ Нет активного розыгрыша для очистки.")
                await call.answer()
                return
            
            count = await reset_raffle_users_data(pool, active_raffle["id"])
            await call.message.edit_text(
                f"✅ <b>Данные очищены!</b>\n\n"
                f"Сброшены данные для {count} пользователей текущего розыгрыша.\n\n"
                f"Обнулены:\n"
                f"• Рефералы\n"
                f"• Статус подписки\n"
                f"• Статус участия\n"
                f"• Привязка к розыгрышу",
                parse_mode="HTML"
            )
        
        elif call.data == "clear_all_data":
            count = await reset_all_users_data(pool)
            await call.message.edit_text(
                f"✅ <b>Все данные очищены!</b>\n\n"
                f"Сброшены данные для {count} пользователей.\n\n"
                f"Обнулены:\n"
                f"• Рефералы\n"
                f"• Статус подписки\n"
                f"• Статус участия\n"
                f"• Привязка к розыгрышу\n"
                f"• Пригласившие пользователи",
                parse_mode="HTML"
            )
        
        elif call.data == "delete_all_users":
            count = await delete_all_users(pool)
            await call.message.edit_text(
                f"✅ <b>Все пользователи удалены!</b>\n\n"
                f"Удалено {count} пользователей из базы данных.\n\n"
                f"База данных полностью очищена.",
                parse_mode="HTML"
            )
        
        await call.answer("Готово!")
    except Exception as e:
        await call.message.edit_text(
            f"❌ Ошибка при очистке данных:\n{str(e)}",
            parse_mode="HTML"
        )
        await call.answer("Произошла ошибка!", show_alert=True)


# Админ: создание нового розыгрыша (FSM)
@dp.message(lambda m: m.text == "➕ Создать розыгрыш" and m.from_user.id == ADMIN_ID)
async def cmd_create_raffle(msg: types.Message, state: FSMContext):
    """Начать создание нового розыгрыша"""
    kb = get_keyboard_for_user(msg.from_user.id)
    await state.set_state(CreateRaffleStates.waiting_for_description)
    await msg.answer(
        "📝 Создание нового розыгрыша\n\n"
        "Шаг 1/4: Отправь описание розыгрыша.\n"
        "Это текст, который будут видеть участники.",
        reply_markup=kb
    )


@dp.message(StateFilter(CreateRaffleStates.waiting_for_description))
async def process_description(msg: types.Message, state: FSMContext):
    """Обработка описания розыгрыша"""
    if msg.from_user.id != ADMIN_ID:
        await state.clear()
        return
    
    await state.update_data(description=msg.text)
    await state.set_state(CreateRaffleStates.waiting_for_start_time)
    kb = get_keyboard_for_user(msg.from_user.id)
    await msg.answer(
        "⏰ Шаг 2/4: Отправь дату и время начала розыгрыша.\n\n"
        "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
        "Пример: 25.12.2024 12:00\n\n"
        "Или отправь 'сейчас' для начала с текущего момента.",
        reply_markup=kb
    )


@dp.message(StateFilter(CreateRaffleStates.waiting_for_start_time))
async def process_start_time(msg: types.Message, state: FSMContext):
    """Обработка времени начала"""
    if msg.from_user.id != ADMIN_ID:
        await state.clear()
        return
    
    try:
        if msg.text.lower() == "сейчас":
            start_time = datetime.now()
        else:
            start_time = datetime.strptime(msg.text, "%d.%m.%Y %H:%M")
        
        await state.update_data(start_time=start_time)
        await state.set_state(CreateRaffleStates.waiting_for_end_time)
        kb = get_keyboard_for_user(msg.from_user.id)
        await msg.answer(
            f"✅ Время начала: {start_time.strftime('%d.%m.%Y %H:%M')}\n\n"
            "⏰ Шаг 3/4: Отправь дату и время окончания розыгрыша.\n\n"
            "Формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Пример: 31.12.2024 23:59",
            reply_markup=kb
        )
    except ValueError:
        kb = get_keyboard_for_user(msg.from_user.id)
        await msg.answer(
            "❌ Неверный формат даты. Используй формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Пример: 25.12.2024 12:00",
            reply_markup=kb
        )


@dp.message(StateFilter(CreateRaffleStates.waiting_for_end_time))
async def process_end_time(msg: types.Message, state: FSMContext):
    """Обработка времени окончания"""
    if msg.from_user.id != ADMIN_ID:
        await state.clear()
        return
    
    try:
        end_time = datetime.strptime(msg.text, "%d.%m.%Y %H:%M")
        data = await state.get_data()
        start_time = data["start_time"]
        
        if end_time <= start_time:
            kb = get_keyboard_for_user(msg.from_user.id)
            await msg.answer(
                "❌ Время окончания должно быть позже времени начала.",
                reply_markup=kb
            )
            return
        
        await state.update_data(end_time=end_time)
        await state.set_state(CreateRaffleStates.waiting_for_channels)
        kb = get_keyboard_for_user(msg.from_user.id)
        await msg.answer(
            f"✅ Время окончания: {end_time.strftime('%d.%m.%Y %H:%M')}\n\n"
            "📢 Шаг 4/4: Отправь каналы, на которые нужно подписаться для участия.\n\n"
            "Формат: каждую ссылку на канал с новой строки или через запятую.\n"
            "Пример:\n"
            "@channel1\n"
            "@channel2\n\n"
            "Или отправь 'пропустить', если каналы не требуются.",
            reply_markup=kb
        )
    except ValueError:
        kb = get_keyboard_for_user(msg.from_user.id)
        await msg.answer(
            "❌ Неверный формат даты. Используй формат: ДД.ММ.ГГГГ ЧЧ:ММ\n"
            "Пример: 31.12.2024 23:59",
            reply_markup=kb
        )


@dp.message(StateFilter(CreateRaffleStates.waiting_for_channels))
async def process_channels(msg: types.Message, state: FSMContext):
    """Обработка каналов и завершение создания розыгрыша"""
    if msg.from_user.id != ADMIN_ID:
        await state.clear()
        return
    
    global pool
    data = await state.get_data()
    
    # Парсим каналы
    channels = []
    if msg.text.lower() != "пропустить":
        # Разделяем по переносам строк или запятым
        raw_channels = msg.text.replace(",", "\n").split("\n")
        for ch in raw_channels:
            ch = ch.strip()
            if ch:
                # Убираем @ если есть
                if ch.startswith("@"):
                    channels.append(ch)
                elif ch.startswith("https://t.me/"):
                    # Извлекаем username из ссылки
                    username = ch.split("/")[-1]
                    channels.append(f"@{username}")
                else:
                    channels.append(f"@{ch}")
    
    # Создаем розыгрыш
    try:
        raffle_id, raffle_link = await create_raffle(
            pool,
            msg.from_user.id,
            data["description"],
            data["start_time"],
            data["end_time"],
            channels
        )
        
        bot_username = (await bot.get_me()).username
        user_link = f"https://t.me/{bot_username}?start=raffle_{raffle_link}"
        
        await state.clear()
        kb = get_keyboard_for_user(msg.from_user.id)
        
        channels_text = "\n".join([f"• {ch}" for ch in channels]) if channels else "• Нет каналов"
        
        await msg.answer(
            "✅ <b>Розыгрыш успешно создан!</b>\n\n"
            f"📝 Описание: {data['description']}\n"
            f"⏰ Начало: {data['start_time'].strftime('%d.%m.%Y %H:%M')}\n"
            f"⏰ Окончание: {data['end_time'].strftime('%d.%m.%Y %H:%M')}\n"
            f"📢 Каналы:\n{channels_text}\n\n"
            f"🔗 <b>Ссылка для участников:</b>\n"
            f"<code>{user_link}</code>\n\n"
            "Скопируй эту ссылку и размести в канале!",
            reply_markup=kb,
            parse_mode="HTML"
        )
    except Exception as e:
        await state.clear()
        kb = get_keyboard_for_user(msg.from_user.id)
        await msg.answer(
            f"❌ Ошибка при создании розыгрыша: {e}\n\n"
            "Попробуй создать розыгрыш заново.",
            reply_markup=kb
        )


# Админ: экспорт данных участников
@dp.message(lambda m: m.text == "📤 Экспорт данных" and m.from_user.id == ADMIN_ID)
async def cmd_export_data(msg: types.Message):
    """Экспортировать данные участников в CSV"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    raffle_id = active_raffle["id"] if active_raffle else None
    
    try:
        csv_content = await export_participants_to_csv(pool, raffle_id)
        
        if not csv_content or len(csv_content.strip()) == 0:
            raffle_text = f"активного розыгрыша #{raffle_id}" if raffle_id else "всех розыгрышей"
            await msg.answer(
                f"ℹ️ Нет данных для экспорта.\n\n"
                f"Участников {raffle_text} не найдено.",
                reply_markup=kb
            )
            return
        
        # Добавляем BOM для правильного отображения в Excel
        csv_bytes = csv_content.encode('utf-8-sig')
        
        # Создаем имя файла
        filename = f"participants_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        
        # Подсчитываем количество строк (исключая заголовок)
        line_count = len(csv_content.strip().split('\n')) - 1
        raffle_text = f" активного розыгрыша #{raffle_id}" if raffle_id else " всех розыгрышей"
        
        # Создаем файл для отправки используя BufferedInputFile
        csv_file = BufferedInputFile(csv_bytes, filename=filename)
        
        # Отправляем файл
        await msg.answer_document(
            csv_file,
            caption=(
                f"✅ <b>Экспорт данных завершён</b>\n\n"
                f"📋 Данные участников{raffle_text}\n"
                f"📊 Всего записей: <b>{line_count}</b>\n\n"
                f"💡 Файл сохранён в формате CSV с кодировкой UTF-8 для корректного отображения в Excel."
            ),
            reply_markup=kb,
            parse_mode="HTML"
        )
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        await msg.answer(
            f"❌ <b>Ошибка при экспорте данных</b>\n\n"
            f"Ошибка: {str(e)}\n\n"
            f"Проверь логи для подробной информации.",
            reply_markup=kb,
            parse_mode="HTML"
        )
        print(f"Ошибка экспорта данных: {error_details}")


# Админ: массовое уведомление
@dp.message(lambda m: m.text == "📢 Массовое уведомление" and m.from_user.id == ADMIN_ID)
async def cmd_mass_notification(msg: types.Message, state: FSMContext):
    """Начать процесс массового уведомления"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    active_raffle = await get_active_raffle(pool)
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 Участникам конкурса", callback_data="mass_notif_participants")],
        [InlineKeyboardButton(text="🌐 Всем пользователям бота", callback_data="mass_notif_all_users")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="mass_notif_cancel")]
    ])
    
    text = "📢 <b>Массовое уведомление</b>\n\n"
    text += "Кому отправить уведомление?\n\n"
    
    if active_raffle:
        async with pool.acquire() as conn:
            participants_count = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE current_raffle_id = $1 AND is_participant = TRUE AND is_subscribed = TRUE AND is_banned = FALSE",
                active_raffle["id"]
            )
            all_users_count = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE is_banned = FALSE"
            )
        
        text += (
            f"• <b>Участникам конкурса</b> - получат только участники активного розыгрыша\n"
            f"  (Примерно: {participants_count} человек)\n\n"
            f"• <b>Всем пользователям бота</b> - получат все, кто когда-либо запускал бота\n"
            f"  (Примерно: {all_users_count} человек)"
        )
    else:
        async with pool.acquire() as conn:
            all_users_count = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE is_banned = FALSE"
            )
        
        text += (
            f"⚠️ Нет активного розыгрыша.\n\n"
            f"• <b>Всем пользователям бота</b> - получат все, кто когда-либо запускал бота\n"
            f"  (Примерно: {all_users_count} человек)"
        )
    
    await msg.answer(text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(MassNotificationStates.waiting_for_recipient_type)
    if active_raffle:
        await state.update_data(raffle_id=active_raffle["id"])


@dp.callback_query(lambda c: c.data.startswith("mass_notif_") and c.from_user.id == ADMIN_ID, MassNotificationStates.waiting_for_recipient_type)
async def cb_mass_notification_type(call: types.CallbackQuery, state: FSMContext):
    """Обработка выбора типа получателей"""
    global pool
    
    if call.data == "mass_notif_cancel":
        await call.message.edit_text("❌ Отправка уведомлений отменена.")
        await state.clear()
        await call.answer()
        return
    
    data = await state.get_data()
    raffle_id = data.get("raffle_id")
    
    if call.data == "mass_notif_participants":
        if not raffle_id:
            await call.message.edit_text("❌ Нет активного розыгрыша для отправки уведомлений участникам.")
            await state.clear()
            await call.answer()
            return
        
        active_raffle = await get_active_raffle(pool)
        await call.message.edit_text(
            "📢 <b>Массовое уведомление участникам конкурса</b>\n\n"
            f"Активный розыгрыш: {active_raffle['description'][:50]}...\n\n"
            "Отправь текст сообщения, которое получит каждый участник:\n\n"
            "<i>Можно использовать HTML разметку.</i>",
            parse_mode="HTML"
        )
        await state.set_state(MassNotificationStates.waiting_for_message)
        await state.update_data(notification_type="participants", raffle_id=raffle_id)
        await call.answer()
    
    elif call.data == "mass_notif_all_users":
        await call.message.edit_text(
            "📢 <b>Массовое уведомление всем пользователям бота</b>\n\n"
            "Сообщение получит каждый, кто когда-либо запускал бота.\n\n"
            "Отправь текст сообщения:\n\n"
            "<i>Можно использовать HTML разметку.</i>",
            parse_mode="HTML"
        )
        await state.set_state(MassNotificationStates.waiting_for_message)
        await state.update_data(notification_type="all_users")
        await call.answer()


@dp.message(MassNotificationStates.waiting_for_message, lambda m: m.from_user.id == ADMIN_ID)
async def process_mass_notification(msg: types.Message, state: FSMContext):
    """Обработать и отправить массовое уведомление"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    notification_type = data.get("notification_type")
    
    message_text = msg.text or msg.caption or ""
    if not message_text:
        await msg.answer("❌ Сообщение не может быть пустым. Попробуй снова.", reply_markup=kb)
        return
    
    if notification_type == "participants":
        raffle_id = data.get("raffle_id")
        await msg.answer("📤 Отправляю уведомления участникам конкурса...", reply_markup=kb)
        success, failed = await send_mass_notification(pool, raffle_id, message_text)
        recipient_text = "участникам конкурса"
    
    elif notification_type == "all_users":
        await msg.answer("📤 Отправляю уведомления всем пользователям бота...", reply_markup=kb)
        success, failed = await send_mass_notification_to_all_users(pool, message_text)
        recipient_text = "всем пользователям бота"
    
    else:
        await msg.answer("❌ Ошибка: неизвестный тип получателей.", reply_markup=kb)
        await state.clear()
        return
    
    await msg.answer(
        f"✅ <b>Уведомления отправлены {recipient_text}!</b>\n\n"
        f"• Успешно: {success}\n"
        f"{f'• Не удалось: {failed}' if failed > 0 else ''}",
        reply_markup=kb,
        parse_mode="HTML"
    )
    
    await state.clear()


# Админ: статистика пользователя
@dp.message(lambda m: m.text == "👤 Статистика пользователя" and m.from_user.id == ADMIN_ID)
async def cmd_user_stats(msg: types.Message, state: FSMContext):
    """Получить статистику по пользователю"""
    global pool
    
    await msg.answer(
        "👤 <b>Статистика пользователя</b>\n\n"
        "Отправь User ID пользователя для получения детальной статистики:",
        parse_mode="HTML"
    )
    
    await state.set_state("waiting_user_id")


@dp.message(lambda m: m.text and m.text.isdigit() and m.from_user.id == ADMIN_ID)
async def process_user_stats(msg: types.Message, state: FSMContext):
    """Обработать запрос статистики пользователя"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    if await state.get_state() != "waiting_user_id":
        return
    
    user_id = int(msg.text)
    stats = await get_user_detailed_stats(pool, user_id)
    
    if not stats:
        await msg.answer(f"❌ Пользователь с ID {user_id} не найден.", reply_markup=kb)
        await state.clear()
        return
    
    user = stats["user"]
    inviter = stats["inviter"]
    invited = stats["invited"]
    raffles = stats["raffles_participated"]
    
    text = (
        f"👤 <b>Статистика пользователя</b>\n\n"
        f"<b>ID:</b> {user['user_id']}\n"
        f"<b>Username:</b> @{user['username'] or 'нет'}\n"
        f"<b>Рефералов:</b> {user['confirmed_referrals']}\n"
        f"<b>Реферальный код:</b> {user['referral_code'] or 'нет'}\n"
        f"<b>Подписан:</b> {'Да' if user['is_subscribed'] else 'Нет'}\n"
        f"<b>Участник:</b> {'Да' if user['is_participant'] else 'Нет'}\n"
        f"<b>Забанен:</b> {'Да' if user['is_banned'] else 'Нет'}\n"
        f"<b>Создан:</b> {user['created_at'].strftime('%d.%m.%Y %H:%M') if user['created_at'] else 'N/A'}\n\n"
    )
    
    if inviter:
        text += f"<b>Пригласил:</b> @{inviter['username'] or 'нет'} (ID: {inviter['user_id']})\n\n"
    
    text += f"<b>Приглашено пользователей:</b> {len(invited)}\n"
    if invited:
        text += "<b>Приглашённые:</b>\n"
        for inv in invited[:10]:
            status = "✅ подписан" if inv['is_subscribed'] else "❌ не подписан"
            text += f"• @{inv['username'] or 'нет'} (ID: {inv['user_id']}) - {status}\n"
        if len(invited) > 10:
            text += f"... и ещё {len(invited) - 10}\n"
    
    text += f"\n<b>Участвовал в розыгрышах:</b> {len(raffles)}\n"
    if raffles:
        for r in raffles[:5]:
            text += f"• #{r['id']}: {r['description'][:30]}... ({r['status']})\n"
    
    await msg.answer(text, reply_markup=kb, parse_mode="HTML")
    await state.clear()


# Админ: бан/разбан пользователей
@dp.message(lambda m: m.text == "🚫 Бан/разбан" and m.from_user.id == ADMIN_ID)
async def cmd_user_ban_menu(msg: types.Message):
    """Меню бана/разбана пользователей"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Забанить пользователя", callback_data="ban_user")],
        [InlineKeyboardButton(text="✅ Разбанить пользователя", callback_data="unban_user")],
        [InlineKeyboardButton(text="📋 Список забаненных", callback_data="list_banned")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_ban")]
    ])
    
    await msg.answer(
        "🚫 <b>Управление банами</b>\n\n"
        "Выбери действие:",
        reply_markup=keyboard,
        parse_mode="HTML"
    )


@dp.callback_query(lambda c: c.data in ["ban_user", "unban_user", "list_banned", "cancel_ban"] and c.from_user.id == ADMIN_ID)
async def cb_user_ban_menu(call: types.CallbackQuery, state: FSMContext):
    """Обработка выбора в меню бана"""
    global pool
    
    if call.data == "cancel_ban":
        await call.message.edit_text("❌ Отменено.")
        await call.answer()
        return
    
    elif call.data == "list_banned":
        async with pool.acquire() as conn:
            banned = await conn.fetch(
                "SELECT bu.user_id, bu.reason, bu.banned_at, u.username FROM banned_users bu JOIN users u ON bu.user_id = u.user_id ORDER BY bu.banned_at DESC"
            )
        
        if not banned:
            await call.message.edit_text("✅ Нет забаненных пользователей.")
            await call.answer()
            return
        
        text = "🚫 <b>Забаненные пользователи:</b>\n\n"
        for b in banned[:20]:
            text += f"• @{b['username'] or 'нет'} (ID: {b['user_id']})\n"
            if b['reason']:
                text += f"  Причина: {b['reason']}\n"
            text += f"  Забанен: {b['banned_at'].strftime('%d.%m.%Y %H:%M')}\n\n"
        
        await call.message.edit_text(text, parse_mode="HTML")
        await call.answer()
        return
    
    elif call.data == "ban_user":
        await call.message.edit_text(
            "🚫 <b>Забанить пользователя</b>\n\n"
            "Отправь User ID пользователя для бана:",
            parse_mode="HTML"
        )
        await state.set_state(UserBanStates.waiting_for_user_id)
        await state.update_data(action="ban")
        await call.answer()
    
    elif call.data == "unban_user":
        await call.message.edit_text(
            "✅ <b>Разбанить пользователя</b>\n\n"
            "Отправь User ID пользователя для разбана:",
            parse_mode="HTML"
        )
        await state.set_state(UserBanStates.waiting_for_user_id)
        await state.update_data(action="unban")
        await call.answer()


@dp.message(UserBanStates.waiting_for_user_id, lambda m: m.from_user.id == ADMIN_ID)
async def process_user_ban_id(msg: types.Message, state: FSMContext):
    """Обработать ID пользователя для бана/разбана"""
    global pool
    
    if not msg.text or not msg.text.isdigit():
        await msg.answer("❌ Некорректный User ID. Отправь числовой ID.")
        return
    
    user_id = int(msg.text)
    data = await state.get_data()
    action = data.get("action")
    
    if action == "ban":
        await msg.answer("📝 Отправь причину бана (или 'нет' если без причины):")
        await state.update_data(user_id=user_id)
        await state.set_state(UserBanStates.waiting_for_reason)
    
    elif action == "unban":
        success = await unban_user(pool, user_id)
        if success:
            await msg.answer(f"✅ Пользователь {user_id} разбанен.", reply_markup=get_keyboard_for_user(msg.from_user.id))
        else:
            await msg.answer(f"❌ Ошибка при разбане пользователя {user_id}.", reply_markup=get_keyboard_for_user(msg.from_user.id))
        await state.clear()


@dp.message(UserBanStates.waiting_for_reason, lambda m: m.from_user.id == ADMIN_ID)
async def process_user_ban_reason(msg: types.Message, state: FSMContext):
    """Обработать причину бана"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    data = await state.get_data()
    user_id = data.get("user_id")
    reason = msg.text if msg.text.lower() != "нет" else None
    
    success = await ban_user(pool, user_id, msg.from_user.id, reason)
    
    if success:
        await msg.answer(
            f"✅ Пользователь {user_id} забанен.\n"
            f"{f'Причина: {reason}' if reason else ''}",
            reply_markup=kb
        )
    else:
        await msg.answer(f"❌ Ошибка при бане пользователя {user_id}.", reply_markup=kb)
    
    await state.clear()


# Админ: проверка подписок
@dp.message(lambda m: m.text == "🔄 Проверка подписок" and m.from_user.id == ADMIN_ID)
async def cmd_check_subscriptions(msg: types.Message):
    """Проверить подписки всех участников"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    await msg.answer("🔄 Проверяю подписки участников... Это может занять некоторое время.", reply_markup=kb)
    
    checked, unsubscribed = await check_all_subscriptions(pool)
    
    await msg.answer(
        f"✅ <b>Проверка завершена</b>\n\n"
        f"• Проверено участников: {checked}\n"
        f"• Отписавшихся: {unsubscribed}\n\n"
        f"{'⚠️ Отписавшиеся участники исключены из розыгрыша.' if unsubscribed > 0 else '✅ Все участники подписаны на необходимые каналы.'}",
        reply_markup=kb,
        parse_mode="HTML"
    )


# Админ: шаблоны розыгрышей
@dp.message(lambda m: m.text == "📋 Шаблоны" and m.from_user.id == ADMIN_ID)
async def cmd_templates_menu(msg: types.Message):
    """Меню шаблонов розыгрышей"""
    global pool
    kb = get_keyboard_for_user(msg.from_user.id)
    
    templates = await get_raffle_templates(pool, msg.from_user.id)
    
    if not templates:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Создать шаблон", callback_data="create_template")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_template")]
        ])
    else:
        keyboard_buttons = []
        for t in templates[:10]:
            keyboard_buttons.append([InlineKeyboardButton(text=f"📋 {t['name']}", callback_data=f"use_template_{t['id']}")])
        keyboard_buttons.append([InlineKeyboardButton(text="➕ Создать шаблон", callback_data="create_template")])
        keyboard_buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_template")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    
    text = "📋 <b>Шаблоны розыгрышей</b>\n\n"
    if templates:
        text += "Твои шаблоны:\n"
        for t in templates[:5]:
            text += f"• {t['name']}\n"
        text += "\nВыбери шаблон для использования или создай новый:"
    else:
        text += "У тебя пока нет шаблонов. Создай первый шаблон:"
    
    await msg.answer(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(lambda c: c.data.startswith("use_template_") and c.from_user.id == ADMIN_ID)
async def cb_use_template(call: types.CallbackQuery):
    """Использовать шаблон для создания розыгрыша"""
    global pool
    
    template_id = int(call.data.replace("use_template_", ""))
    templates = await get_raffle_templates(pool, call.from_user.id)
    template = next((t for t in templates if t['id'] == template_id), None)
    
    if not template:
        await call.answer("❌ Шаблон не найден.", show_alert=True)
        return
    
    # Создаем розыгрыш на основе шаблона
    start_time = datetime.now() + timedelta(hours=template['start_time_offset_hours'])
    end_time = start_time + timedelta(hours=template['duration_hours'])
    
    raffle_id, admin_link = await create_raffle(
        pool,
        call.from_user.id,
        template['description'],
        start_time,
        end_time,
        template['channels'] or []
    )
    
    bot_username = (await bot.get_me()).username
    user_link = f"https://t.me/{bot_username}?start=raffle_{admin_link}"
    
    await call.message.edit_text(
        f"✅ <b>Розыгрыш создан из шаблона!</b>\n\n"
        f"<b>Шаблон:</b> {template['name']}\n"
        f"<b>Описание:</b> {template['description']}\n"
        f"<b>Начало:</b> {start_time.strftime('%d.%m.%Y %H:%M')}\n"
        f"<b>Окончание:</b> {end_time.strftime('%d.%m.%Y %H:%M')}\n\n"
        f"<b>Ссылка для участников:</b>\n<code>{user_link}</code>",
        parse_mode="HTML"
    )
    await call.answer()


# Обработчик для всех остальных сообщений
@dp.message()
async def handle_other_messages(msg: types.Message):
    """Обработчик для всех остальных сообщений"""
    kb = get_keyboard_for_user(msg.from_user.id)
    await msg.answer(
        "Используй кнопки внизу для навигации по боту.\n"
        "Или отправь /start для начала работы.",
        reply_markup=kb
    )




# =========================================
# Запуск
# =========================================
async def main():
    global pool
    pool = await create_db_pool()
    await init_db(pool)
    print("DB ready, бот запускается...")
    
    # Запускаем фоновую задачу для проверки завершенных розыгрышей
    asyncio.create_task(raffle_checker_task())
    print("Фоновая задача проверки розыгрышей запущена")
    
    # Запускаем фоновую задачу для автоматической проверки подписок
    asyncio.create_task(subscription_checker_task())
    print("Фоновая задача проверки подписок запущена")
    
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
