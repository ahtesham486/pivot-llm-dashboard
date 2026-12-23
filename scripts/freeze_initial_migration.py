"""One-time authoring utility. Do not rerun after deploying revision 0001."""

from pathlib import Path

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models.entities import Base

dialect = postgresql.dialect()
statements = ["CREATE EXTENSION IF NOT EXISTS vector"]
for table in Base.metadata.sorted_tables:
    statements.append(str(CreateTable(table).compile(dialect=dialect)).strip())
    for index in sorted(table.indexes, key=lambda item: item.name):
        statements.append(str(CreateIndex(index).compile(dialect=dialect)).strip())
source = '"""Initial PostgreSQL schema, frozen independently of application models."""\nfrom alembic import op\n\nrevision = "0001"\ndown_revision = None\n\n\ndef upgrade():\n'
for statement in statements:
    source += f"    op.execute({statement!r})\n"
source += "\n\ndef downgrade():\n"
for table in reversed(Base.metadata.sorted_tables):
    source += f'    op.execute("DROP TABLE {table.name}")\n'
Path("migrations/versions/0001_initial.py").write_text(source, encoding="utf-8")
print("Frozen initial migration")
