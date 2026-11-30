from alembic import context
from sqlalchemy import create_engine, pool

from app.config import Settings
from app.models import Base


def run_migrations() -> None:
    url = Settings().database_url
    if context.is_offline_mode():
        context.configure(
            dialect_name=url.get_backend_name(),
            literal_binds=True,
            target_metadata=Base.metadata,
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
