"""Instagram-first auth: require username, make email/password optional."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(100)")
    op.execute(
        """
        UPDATE users
        SET username = COALESCE(
            NULLIF(split_part(email, '@', 1), ''),
            'user_' || substr(replace(id, '-', ''), 1, 12)
        )
        WHERE username IS NULL OR username = ''
        """
    )
    op.execute(
        """
        DO $$
        DECLARE dup RECORD;
        BEGIN
            FOR dup IN
                SELECT username FROM users GROUP BY username HAVING COUNT(*) > 1
            LOOP
                UPDATE users
                SET username = username || '_' || substr(replace(id, '-', ''), 1, 8)
                WHERE id IN (
                    SELECT id FROM users WHERE username = dup.username ORDER BY created_at OFFSET 1
                );
            END LOOP;
        END $$;
        """
    )
    op.execute("ALTER TABLE users ALTER COLUMN username SET NOT NULL")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)")
    op.execute("ALTER TABLE users ALTER COLUMN email DROP NOT NULL")
    op.execute("ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL")


def downgrade():
    op.execute(
        "UPDATE users SET email = COALESCE(email, lower(username) || '@legacy.local') WHERE email IS NULL"
    )
    op.execute(
        "UPDATE users SET password_hash = COALESCE(password_hash, '!') WHERE password_hash IS NULL"
    )
    op.execute("ALTER TABLE users ALTER COLUMN email SET NOT NULL")
    op.execute("ALTER TABLE users ALTER COLUMN password_hash SET NOT NULL")
    op.execute("DROP INDEX IF EXISTS ix_users_username")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS username")
