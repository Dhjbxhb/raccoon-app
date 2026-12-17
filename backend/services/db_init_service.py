"""
Database Initialization Service

Creates indexes and initializes collections for the Raccoon app.
Explicit provisioning only, using an approved isolated database.
"""

import logging
from services.db_service import get_database
from models.user import USER_INDEXES
from models.guest import GUEST_INDEXES

logger = logging.getLogger(__name__)


async def create_indexes():
    """Create all necessary database indexes"""
    db = get_database()
    
    # User indexes
    logger.info("Creating user collection indexes...")
    for index_config in USER_INDEXES:
        try:
            keys = index_config["keys"]
            options = {k: v for k, v in index_config.items() if k != "keys"}
            await db.users.create_index(keys, **options)
        except Exception as e:
            logger.warning(f"Index creation warning (users): {e}")
    
    # Guest indexes
    logger.info("Creating guest collection indexes...")
    for index_config in GUEST_INDEXES:
        try:
            keys = index_config["keys"]
            options = {k: v for k, v in index_config.items() if k != "keys"}
            await db.guests.create_index(keys, **options)
        except Exception as e:
            logger.warning(f"Index creation warning (guests): {e}")
    
    # Reports indexes
    logger.info("Creating reports collection indexes...")
    try:
        await db.reports.create_index([("report_id", 1)], unique=True, sparse=True)
        await db.reports.create_index([("reporter_id", 1)])
        await db.reports.create_index([("reported_id", 1)])
        await db.reports.create_index([("status", 1)])
        await db.reports.create_index([("created_at", -1)])
    except Exception as e:
        logger.warning(f"Index creation warning (reports): {e}")
    
    # Matches indexes
    logger.info("Creating matches collection indexes...")
    try:
        await db.matches.create_index([("match_id", 1)], unique=True, sparse=True)
        await db.matches.create_index([("user1_id", 1)])
        await db.matches.create_index([("user2_id", 1)])
        await db.matches.create_index([("created_at", -1)])
        await db.matches.create_index([("status", 1)])
    except Exception as e:
        logger.warning(f"Index creation warning (matches): {e}")
    
    # Messages indexes
    logger.info("Creating messages collection indexes...")
    try:
        await db.messages.create_index([("message_id", 1)], unique=True, sparse=True)
        await db.messages.create_index([("session_id", 1)])
        await db.messages.create_index([("sender_id", 1)])
        await db.messages.create_index([("created_at", -1)])
    except Exception as e:
        logger.warning(f"Index creation warning (messages): {e}")
    
    # Blocked users indexes
    logger.info("Creating blocked_users collection indexes...")
    try:
        await db.blocked_users.create_index([("blocker_id", 1), ("blocked_id", 1)], unique=True, sparse=True)
        await db.blocked_users.create_index([("blocker_id", 1)])
        await db.blocked_users.create_index([("blocked_id", 1)])
    except Exception as e:
        logger.warning(f"Index creation warning (blocked_users): {e}")
    
    # Sessions indexes
    logger.info("Creating sessions collection indexes...")
    try:
        await db.sessions.create_index([("session_id", 1)], unique=True)
        await db.sessions.create_index([("user1_id", 1)])
        await db.sessions.create_index([("user2_id", 1)])
        await db.sessions.create_index([("status", 1)])
        await db.sessions.create_index([("start_time", -1)])
        await db.sessions.create_index([("end_time", -1)])
        await db.sessions.create_index([("end_reason", 1)])
        # Compound indexes for user history queries
        await db.sessions.create_index([("user1_id", 1), ("start_time", -1)])
        await db.sessions.create_index([("user2_id", 1), ("start_time", -1)])
        await db.sessions.create_index([("status", 1), ("start_time", -1)])
    except Exception as e:
        logger.warning(f"Index creation warning (sessions): {e}")
    
    logger.info("Database indexes creation complete!")


async def initialize_database():
    """Initialize an isolated database after opening its configured client."""
    logger.info("Initializing database...")
    await create_indexes()
    logger.info("Database initialization complete!")
