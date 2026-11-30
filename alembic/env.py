from alembic import context
from sqlalchemy import create_engine, pool

from app.config import Settings


def run_migrations() -> None:
    url = Settings().database_url
    if context.is_offline_mode():
        context.configure(dialect_name=url.get_backend_name(), literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
