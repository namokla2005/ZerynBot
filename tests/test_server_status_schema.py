import sqlite3


def test_existing_guilds_migrate_without_losing_data(temp_db):
    import database

    with sqlite3.connect(temp_db) as conn:
        conn.execute("INSERT INTO guilds (guild_id, language) VALUES ('123', 'en')")
    database.init_db()
    database.init_db()
    with sqlite3.connect(temp_db) as conn:
        row = conn.execute(
            "SELECT language, server_status_enabled, server_status_config FROM guilds WHERE guild_id='123'"
        ).fetchone()
    assert row == ('en', 0, '{}')
