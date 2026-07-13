import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TypeVar, Union

from loguru import logger
from surrealdb import AsyncSurreal, RecordID  # type: ignore

T = TypeVar("T", Dict[str, Any], List[Dict[str, Any]])


class DatabaseConnectionPool:
    """Small process-local pool of authenticated SurrealDB WebSockets."""

    def __init__(self) -> None:
        self.max_size = max(1, int(os.getenv("SURREAL_POOL_SIZE", "4")))
        self._queue: asyncio.Queue[AsyncSurreal] | None = None
        self._create_lock: asyncio.Lock | None = None
        self._connections: set[AsyncSurreal] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing = False

    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        # A process normally owns one event loop. Reinitializing here keeps
        # CLI commands and isolated async tests safe when they create another.
        self._loop = loop
        self._queue = asyncio.Queue()
        self._create_lock = asyncio.Lock()
        self._connections = set()
        self._closing = False

    async def _create_connection(self) -> AsyncSurreal:
        db = AsyncSurreal(get_database_url())
        try:
            await db.signin(
                {
                    "username": os.environ.get("SURREAL_USER"),
                    "password": get_database_password(),
                }
            )
            await db.use(
                os.environ.get("SURREAL_NAMESPACE"),
                os.environ.get("SURREAL_DATABASE"),
            )
            self._connections.add(db)
            return db
        except Exception:
            await db.close()
            raise

    async def acquire(self) -> AsyncSurreal:
        self._ensure_loop()
        assert self._queue is not None
        assert self._create_lock is not None

        try:
            return self._queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

        async with self._create_lock:
            try:
                return self._queue.get_nowait()
            except asyncio.QueueEmpty:
                if len(self._connections) < self.max_size:
                    return await self._create_connection()

        return await self._queue.get()

    async def release(self, db: AsyncSurreal, *, broken: bool = False) -> None:
        self._ensure_loop()
        assert self._queue is not None
        if broken or self._closing:
            self._connections.discard(db)
            try:
                await db.close()
            except Exception:
                pass
            return
        await self._queue.put(db)

    async def close(self) -> None:
        self._ensure_loop()
        self._closing = True
        connections = list(self._connections)
        self._connections.clear()
        for db in connections:
            try:
                await db.close()
            except Exception:
                pass
        self._queue = asyncio.Queue()
        self._closing = False


_database_pool = DatabaseConnectionPool()


def get_database_url():
    """Get database URL with backward compatibility"""
    surreal_url = os.getenv("SURREAL_URL")
    if surreal_url:
        return surreal_url

    # Fallback to old format - WebSocket URL format
    address = os.getenv("SURREAL_ADDRESS", "localhost")
    port = os.getenv("SURREAL_PORT", "8000")
    return f"ws://{address}/rpc:{port}"


def get_database_password():
    """Get password with backward compatibility"""
    return os.getenv("SURREAL_PASSWORD") or os.getenv("SURREAL_PASS")


def parse_record_ids(obj: Any) -> Any:
    """Recursively parse and convert RecordIDs into strings."""
    if isinstance(obj, dict):
        return {k: parse_record_ids(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [parse_record_ids(item) for item in obj]
    elif isinstance(obj, RecordID):
        return str(obj)
    return obj


def ensure_record_id(value: Union[str, RecordID]) -> RecordID:
    """Ensure a value is a RecordID."""
    if isinstance(value, RecordID):
        return value
    return RecordID.parse(value)


@asynccontextmanager
async def db_connection():
    db = await _database_pool.acquire()
    try:
        yield db
    except BaseException:
        await _database_pool.release(db, broken=True)
        raise
    finally:
        if db in _database_pool._connections:
            await _database_pool.release(db)


async def initialize_database_pool() -> None:
    """Open the first connection during application startup."""
    db = await _database_pool.acquire()
    await _database_pool.release(db)


async def close_database_pool() -> None:
    """Close all process-local database connections."""
    await _database_pool.close()


async def repo_query(
    query_str: str, vars: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Execute a SurrealQL query and return the results"""

    async with db_connection() as connection:
        try:
            result = parse_record_ids(await connection.query(query_str, vars))
            if isinstance(result, str):
                raise RuntimeError(result)
            return result
        except RuntimeError as e:
            # RuntimeError is raised for retriable transaction conflicts - log at debug to avoid noise
            logger.debug(str(e))
            raise
        except Exception as e:
            logger.exception(e)
            raise


async def repo_create(table: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Create a new record in the specified table"""
    # Remove 'id' attribute if it exists in data
    data.pop("id", None)
    data["created"] = datetime.now(timezone.utc)
    data["updated"] = datetime.now(timezone.utc)
    try:
        async with db_connection() as connection:
            result = parse_record_ids(await connection.insert(table, data))
            # SurrealDB may return a string error message instead of the expected record
            if isinstance(result, str):
                raise RuntimeError(result)
            return result
    except RuntimeError as e:
        logger.error(str(e))
        raise
    except Exception as e:
        logger.exception(e)
        raise RuntimeError("Failed to create record")


async def repo_relate(
    source: str, relationship: str, target: str, data: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Create a relationship between two records with optional data"""
    if data is None:
        data = {}
    query = f"RELATE {source}->{relationship}->{target} CONTENT $data;"
    # logger.debug(f"Relate query: {query}")

    return await repo_query(
        query,
        {
            "data": data,
        },
    )


async def repo_upsert(
    table: str, id: Optional[str], data: Dict[str, Any], add_timestamp: bool = False
) -> List[Dict[str, Any]]:
    """Create or update a record in the specified table"""
    data.pop("id", None)
    if add_timestamp:
        data["updated"] = datetime.now(timezone.utc)
    query = f"UPSERT {id if id else table} MERGE $data;"
    return await repo_query(query, {"data": data})


async def repo_update(
    table: str, id: str, data: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Update an existing record by table and id"""
    # If id already contains the table name, use it as is
    try:
        if isinstance(id, RecordID) or (":" in id and id.startswith(f"{table}:")):
            record_id = id
        else:
            record_id = f"{table}:{id}"
        data.pop("id", None)
        if "created" in data and isinstance(data["created"], str):
            data["created"] = datetime.fromisoformat(data["created"])
        data["updated"] = datetime.now(timezone.utc)
        query = f"UPDATE {record_id} MERGE $data;"
        # logger.debug(f"Update query: {query}")
        result = await repo_query(query, {"data": data})
        # if isinstance(result, list):
        #     return [_return_data(item) for item in result]
        return parse_record_ids(result)
    except Exception as e:
        raise RuntimeError(f"Failed to update record: {str(e)}")


async def repo_delete(record_id: Union[str, RecordID]):
    """Delete a record by record id"""

    try:
        async with db_connection() as connection:
            return await connection.delete(ensure_record_id(record_id))
    except Exception as e:
        logger.exception(e)
        raise RuntimeError(f"Failed to delete record: {str(e)}")


async def repo_insert(
    table: str, data: List[Dict[str, Any]], ignore_duplicates: bool = False
) -> List[Dict[str, Any]]:
    """Create a new record in the specified table"""
    try:
        async with db_connection() as connection:
            result = parse_record_ids(await connection.insert(table, data))
            # SurrealDB may return a string error message instead of the expected records
            if isinstance(result, str):
                raise RuntimeError(result)
            return result
    except RuntimeError as e:
        if ignore_duplicates and "already contains" in str(e):
            return []
        # Log transaction conflicts at debug level (they are expected during concurrent operations)
        error_str = str(e).lower()
        if "transaction" in error_str or "conflict" in error_str:
            logger.debug(str(e))
        else:
            logger.error(str(e))
        raise
    except Exception as e:
        if ignore_duplicates and "already contains" in str(e):
            return []
        logger.exception(e)
        raise RuntimeError("Failed to create record")
