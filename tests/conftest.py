from collections.abc import AsyncGenerator
import io
from typing import Optional

from cryptography.fernet import Fernet
import pikepdf
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.adapters.storage import InMemoryStorageBackend
from backend.app.db.models import Base
from backend.app.db.session import create_engine_and_sessionmaker


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode("utf-8")


@pytest.fixture
def memory_storage() -> InMemoryStorageBackend:
    return InMemoryStorageBackend(bucket_name="test-ca-docs")


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine, session_factory = create_engine_and_sessionmaker("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def make_sample_pdf(password: Optional[str] = None) -> bytes:
    """Create a valid minimal single-page PDF using pikepdf, optionally encrypted."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(595, 842))
    out = io.BytesIO()
    if password is not None:
        encryption = pikepdf.Encryption(
            owner=f"{password}_owner",
            user=password,
            R=6,
        )
        pdf.save(out, encryption=encryption)
    else:
        pdf.save(out)
    return out.getvalue()
