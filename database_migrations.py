"""
Database migrations for Victor-style command center
Implements unified timeline, review queue, scheduled jobs, and notification logging
"""

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional


class DatabaseMigrations:
    """Handles database schema migrations for Victor-style command center"""
    
    def __init__(self, db_path: str = "khursheed.db"):
        self.db_path = Path(db_path)
        
    def get_connection(self) -> sqlite3.Connection:
        """Get database connection with proper configuration"""
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            check_same_thread=False
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
        
    def run_all_migrations(self, verbose: bool = True) -> None:
        """Run all migrations in sequence"""
        with self.get_connection() as conn:
            # Create migration tracking table first
            self._create_migration_table(conn)
            
            # Run each migration if not already applied
            migrations = [
                (1, "create_skill_runs_v2", self._migrate_skill_runs_to_append_only),
                (2, "create_pending_actions", self._create_pending_actions_table),
                (3, "create_scheduled_jobs", self._create_scheduled_jobs_table),
                (4, "create_notification_log", self._create_notification_log_table),
                (5, "create_unified_timeline_view", self._create_unified_timeline_view),
                (6, "create_skill_registry", self._create_skill_registry_table),
                (7, "create_skill_configuration", self._create_skill_configuration_tables),
                (8, "add_pending_actions_source_key", self._add_pending_actions_source_key),
                (9, "create_open_loops", self._create_open_loops_table),
                (10, "create_chat_turns", self._create_chat_turns_table),
                (11, "create_bill_suppressions", self._create_bill_suppressions_table),
                (12, "create_billers", self._create_billers_table),
                (13, "create_desk_settings", self._create_desk_settings_table),
                (14, "create_telegram_actions", self._create_telegram_actions_table),
            ]
            
            for version, name, migration_func in migrations:
                if not self._is_migration_applied(conn, version):
                    if verbose:
                        print(f"Applying migration {version}: {name}")
                    migration_func(conn)
                    self._mark_migration_applied(conn, version, name)
                    if verbose:
                        print(f"✓ Migration {version} completed")
                elif verbose:
                    print(f"Migration {version}: {name} already applied")
    
    def _create_migration_table(self, conn: sqlite3.Connection) -> None:
        """Create table to track applied migrations"""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
        """)
        
    def _is_migration_applied(self, conn: sqlite3.Connection, version: int) -> bool:
        """Check if migration is already applied"""
        cursor = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
        )
        return cursor.fetchone() is not None
        
    def _mark_migration_applied(self, conn: sqlite3.Connection, version: int, name: str) -> None:
        """Mark migration as applied"""
        conn.execute(
            """INSERT INTO schema_migrations (version, name, applied_at) 
               VALUES (?, ?, ?)""",
            (version, name, datetime.now(timezone.utc).isoformat())
        )
        
    def _migrate_skill_runs_to_append_only(self, conn: sqlite3.Connection) -> None:
        """Migration 1: Convert skill_runs to append-only with run_id"""
        
        # Check if old table exists
        cursor = conn.execute("""
            SELECT name FROM sqlite_master 
            WHERE type='table' AND name='skill_runs'
        """)
        
        if cursor.fetchone():
            # Rename old table
            conn.execute("ALTER TABLE skill_runs RENAME TO skill_runs_old")
        
        # Create new append-only skill_runs table
        conn.execute("""
            CREATE TABLE skill_runs (
                run_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                skill_name TEXT NOT NULL,
                executed_at TEXT NOT NULL,
                result_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'completed',
                error_message TEXT,
                execution_time_ms INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        
        # Create indexes for efficient querying
        conn.execute("""
            CREATE INDEX idx_skill_runs_task_id ON skill_runs(task_id)
        """)
        conn.execute("""
            CREATE INDEX idx_skill_runs_skill_name ON skill_runs(skill_name)
        """)
        conn.execute("""
            CREATE INDEX idx_skill_runs_executed_at ON skill_runs(executed_at)
        """)
        
        # Migrate data from old table if it exists
        cursor = conn.execute("""
            SELECT name FROM sqlite_master 
            WHERE type='table' AND name='skill_runs_old'
        """)
        
        if cursor.fetchone():
            conn.execute("""
                INSERT INTO skill_runs 
                (run_id, task_id, skill_name, executed_at, result_json, status, created_at)
                SELECT 
                    hex(randomblob(16)) as run_id,
                    task_id,
                    skill_name, 
                    executed_at,
                    result_json,
                    'completed' as status,
                    executed_at as created_at
                FROM skill_runs_old
            """)
            
            # Drop old table
            conn.execute("DROP TABLE skill_runs_old")
        
        # Create view for latest run per task/skill (backward compatibility)
        conn.execute("""
            CREATE VIEW latest_skill_runs AS
            SELECT sr.*
            FROM skill_runs sr
            INNER JOIN (
                SELECT task_id, skill_name, MAX(executed_at) as max_executed_at
                FROM skill_runs
                GROUP BY task_id, skill_name
            ) latest ON sr.task_id = latest.task_id 
                    AND sr.skill_name = latest.skill_name
                    AND sr.executed_at = latest.max_executed_at
        """)
        
    def _create_pending_actions_table(self, conn: sqlite3.Connection) -> None:
        """Migration 2: Create pending_actions table for review/approve flow"""
        conn.execute("""
            CREATE TABLE pending_actions (
                action_id TEXT PRIMARY KEY,
                action_type TEXT NOT NULL,  -- 'email', 'notification', 'file_write', etc.
                title TEXT NOT NULL,
                description TEXT,
                payload_json TEXT NOT NULL,  -- JSON data for the action
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                created_by TEXT NOT NULL DEFAULT 'system',
                status TEXT NOT NULL DEFAULT 'pending',  -- 'pending', 'approved', 'rejected', 'executed'
                reviewed_at TEXT,
                reviewed_by TEXT,
                executed_at TEXT,
                error_message TEXT,
                priority INTEGER NOT NULL DEFAULT 0,  -- 0=low, 1=medium, 2=high, 3=urgent
                expires_at TEXT  -- Optional expiration
            )
        """)
        
        # Create indexes
        conn.execute("""
            CREATE INDEX idx_pending_actions_status ON pending_actions(status)
        """)
        conn.execute("""
            CREATE INDEX idx_pending_actions_type ON pending_actions(action_type)
        """)
        conn.execute("""
            CREATE INDEX idx_pending_actions_created_at ON pending_actions(created_at)
        """)
        conn.execute("""
            CREATE INDEX idx_pending_actions_priority ON pending_actions(priority DESC)
        """)
        
    def _create_scheduled_jobs_table(self, conn: sqlite3.Connection) -> None:
        """Migration 3: Create scheduled_jobs table to replace interval_days"""
        conn.execute("""
            CREATE TABLE scheduled_jobs (
                job_id TEXT PRIMARY KEY,
                job_name TEXT NOT NULL UNIQUE,
                job_type TEXT NOT NULL,  -- 'skill', 'bridge_function', 'custom'
                target TEXT NOT NULL,  -- skill name or function name
                payload_json TEXT NOT NULL DEFAULT '{}',
                schedule_type TEXT NOT NULL,  -- 'interval', 'cron', 'one_time'
                schedule_config TEXT NOT NULL,  -- JSON config: {"interval_hours": 24} or {"cron": "0 9 * * 1"}
                next_run_at TEXT NOT NULL,
                last_run_at TEXT,
                last_status TEXT,  -- 'success', 'failed', 'skipped'
                last_error TEXT,
                run_count INTEGER NOT NULL DEFAULT 0,
                enabled BOOLEAN NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        
        # Create indexes
        conn.execute("""
            CREATE INDEX idx_scheduled_jobs_next_run ON scheduled_jobs(next_run_at)
        """)
        conn.execute("""
            CREATE INDEX idx_scheduled_jobs_enabled ON scheduled_jobs(enabled)
        """)
        conn.execute("""
            CREATE INDEX idx_scheduled_jobs_name ON scheduled_jobs(job_name)
        """)
        
    def _create_notification_log_table(self, conn: sqlite3.Connection) -> None:
        """Migration 4: Create notification_log for delivery tracking"""
        conn.execute("""
            CREATE TABLE notification_log (
                log_id TEXT PRIMARY KEY,
                notification_type TEXT NOT NULL,  -- 'email', 'file', 'webhook', etc.
                recipient TEXT NOT NULL,  -- email address, file path, URL, etc.
                subject TEXT,
                content TEXT,
                status TEXT NOT NULL,  -- 'sent', 'failed', 'pending', 'retry'
                sent_at TEXT,
                error_message TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT,  -- Additional context (headers, file size, etc.)
                related_run_id TEXT,  -- Link to skill_runs.run_id if applicable
                related_action_id TEXT,  -- Link to pending_actions.action_id if applicable
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        
        # Create indexes
        conn.execute("""
            CREATE INDEX idx_notification_log_type ON notification_log(notification_type)
        """)
        conn.execute("""
            CREATE INDEX idx_notification_log_status ON notification_log(status)
        """)
        conn.execute("""
            CREATE INDEX idx_notification_log_sent_at ON notification_log(sent_at)
        """)
        conn.execute("""
            CREATE INDEX idx_notification_log_related_run ON notification_log(related_run_id)
        """)
        
    def _create_skill_registry_table(self, conn: sqlite3.Connection) -> None:
        """Migration 6: Create skill_registry for central skill management"""
        conn.execute("""
            CREATE TABLE skill_registry (
                skill_name TEXT PRIMARY KEY,
                skill_class TEXT NOT NULL,
                module_path TEXT NOT NULL,
                description TEXT,
                enabled BOOLEAN NOT NULL DEFAULT 1,
                config_schema TEXT,  -- JSON schema for skill configuration
                last_registered_at TEXT NOT NULL DEFAULT (datetime('now')),
                version TEXT,
                dependencies TEXT,  -- JSON array of required dependencies
                metadata_json TEXT   -- Additional metadata
            )
        """)
        
        # Create index
        conn.execute("""
            CREATE INDEX idx_skill_registry_enabled ON skill_registry(enabled)
        """)
        
    def _create_unified_timeline_view(self, conn: sqlite3.Connection) -> None:
        """Migration 5: Create unified timeline view aggregating all events"""
        conn.execute("""
            CREATE VIEW unified_timeline AS
            -- Skill runs
            SELECT 
                'skill_run' as event_type,
                run_id as event_id,
                skill_name as event_source,
                task_id as event_context,
                executed_at as event_time,
                status as event_status,
                json_object(
                    'skill_name', skill_name,
                    'task_id', task_id,
                    'execution_time_ms', execution_time_ms,
                    'result_summary', CASE 
                        WHEN length(result_json) > 200 
                        THEN substr(result_json, 1, 200) || '...'
                        ELSE result_json 
                    END
                ) as event_data,
                error_message
            FROM skill_runs
            
            UNION ALL
            
            -- Pending actions
            SELECT 
                'pending_action' as event_type,
                action_id as event_id,
                action_type as event_source,
                title as event_context,
                created_at as event_time,
                status as event_status,
                json_object(
                    'action_type', action_type,
                    'priority', priority,
                    'description', description,
                    'created_by', created_by
                ) as event_data,
                error_message
            FROM pending_actions
            
            UNION ALL
            
            -- Notification log
            SELECT 
                'notification' as event_type,
                log_id as event_id,
                notification_type as event_source,
                recipient as event_context,
                COALESCE(sent_at, created_at) as event_time,
                status as event_status,
                json_object(
                    'notification_type', notification_type,
                    'subject', subject,
                    'retry_count', retry_count
                ) as event_data,
                error_message
            FROM notification_log
            
            UNION ALL
            
            -- Scheduled job runs
            SELECT 
                'scheduled_job' as event_type,
                job_id as event_id,
                job_name as event_source,
                target as event_context,
                COALESCE(last_run_at, created_at) as event_time,
                COALESCE(last_status, 'scheduled') as event_status,
                json_object(
                    'job_type', job_type,
                    'schedule_type', schedule_type,
                    'next_run_at', next_run_at,
                    'run_count', run_count
                ) as event_data,
                last_error as error_message
            FROM scheduled_jobs
            
            ORDER BY event_time DESC
        """)
    
    def _create_skill_configuration_tables(self, conn: sqlite3.Connection) -> None:
        """Create skill configuration and management tables"""
        
        # Create skill_configurations table for managing enabled/disabled skills
        conn.execute("""
            CREATE TABLE skill_configurations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT UNIQUE NOT NULL,
                skill_class TEXT NOT NULL,
                skill_module TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                config_json TEXT DEFAULT '{}',
                description TEXT,
                version TEXT DEFAULT '1.0.0',
                dependencies_json TEXT DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                last_loaded_at TEXT,
                load_error TEXT
            )
        """)
        
        # Create skill_api_keys table for managing API keys per skill
        conn.execute("""
            CREATE TABLE skill_api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT NOT NULL,
                key_name TEXT NOT NULL,
                key_value TEXT NOT NULL,
                encrypted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(skill_name, key_name),
                FOREIGN KEY (skill_name) REFERENCES skill_configurations(skill_name) ON DELETE CASCADE
            )
        """)
        
        # Create skill_usage_stats table for tracking skill usage
        conn.execute("""
            CREATE TABLE skill_usage_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT NOT NULL,
                execution_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                total_execution_time_ms INTEGER NOT NULL DEFAULT 0,
                avg_execution_time_ms REAL NOT NULL DEFAULT 0,
                last_executed_at TEXT,
                stats_date TEXT NOT NULL DEFAULT (date('now')),
                UNIQUE(skill_name, stats_date),
                FOREIGN KEY (skill_name) REFERENCES skill_configurations(skill_name) ON DELETE CASCADE
            )
        """)
        
        # Create indexes for efficient querying
        conn.execute("CREATE INDEX idx_skill_configs_enabled ON skill_configurations(enabled)")
        conn.execute("CREATE INDEX idx_skill_configs_name ON skill_configurations(skill_name)")
        conn.execute("CREATE INDEX idx_skill_api_keys_name ON skill_api_keys(skill_name)")
        conn.execute("CREATE INDEX idx_skill_usage_stats_name ON skill_usage_stats(skill_name)")
        conn.execute("CREATE INDEX idx_skill_usage_stats_date ON skill_usage_stats(stats_date)")
        
        # Create trigger to update updated_at timestamp
        conn.execute("""
            CREATE TRIGGER update_skill_config_timestamp 
            AFTER UPDATE ON skill_configurations
            BEGIN
                UPDATE skill_configurations 
                SET updated_at = datetime('now') 
                WHERE id = NEW.id;
            END
        """)
        
        conn.execute("""
            CREATE TRIGGER update_skill_api_keys_timestamp 
            AFTER UPDATE ON skill_api_keys
            BEGIN
                UPDATE skill_api_keys 
                SET updated_at = datetime('now') 
                WHERE id = NEW.id;
            END
        """)
        
        # Insert default skill configurations for existing skills
        default_skills = [
            ('echo', 'EchoSkill', 'skills.echo', 1, '{}', 'Simple echo skill for testing'),
            ('timestamp', 'TimestampSkill', 'skills.timestamp', 1, '{}', 'Returns current timestamp'),
            ('calculator', 'CalculatorSkill', 'skills.calculator', 1, '{}', 'Basic mathematical calculations'),
            ('weather', 'WeatherSkill', 'skills.weather', 1, '{"api_key_required": true}', 'Weather information service'),
            ('file_analyzer', 'FileAnalyzerSkill', 'skills.file_analyzer', 1, '{}', 'Analyzes files and directory structures'),
            ('lead_scout', 'LeadScoutSkill', 'skills.lead_scout', 1, '{}', 'Lead generation and scouting'),
            ('sifter', 'SifterSkill', 'skills.sifter', 1, '{}', 'Data sifting and analysis'),
        ]
        
        for skill_name, skill_class, skill_module, enabled, config_json, description in default_skills:
            conn.execute("""
                INSERT OR IGNORE INTO skill_configurations 
                (skill_name, skill_class, skill_module, enabled, config_json, description)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (skill_name, skill_class, skill_module, enabled, config_json, description))

    def _add_pending_actions_source_key(self, conn: sqlite3.Connection) -> None:
        """Migration 8: Add source_key column to pending_actions table"""
        # Check if source_key column already exists
        cursor = conn.execute("PRAGMA table_info(pending_actions)")
        columns = [row[1] for row in cursor.fetchall()]
        
        if 'source_key' not in columns:
            # Add the source_key column
            conn.execute("""
                ALTER TABLE pending_actions 
                ADD COLUMN source_key TEXT
            """)
            
            # Create unique index on source_key (only for non-null values)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_actions_source_key
                ON pending_actions(source_key) WHERE source_key IS NOT NULL
            """)

    def _create_open_loops_table(self, conn: sqlite3.Connection) -> None:
        """Migration 9: Follow-through items that are not approval-gated side effects."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS open_loops (
                loop_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                source_key TEXT NOT NULL,
                title TEXT NOT NULL,
                detail TEXT,
                due_at TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_open_loops_source_key
            ON open_loops(source_key)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_open_loops_status_created
            ON open_loops(status, created_at)
        """)

    def _create_chat_turns_table(self, conn: sqlite3.Connection) -> None:
        """Migration 10: Hey Eman conversation turns."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_turns (
                turn_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_content TEXT NOT NULL,
                assistant_content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_chat_turns_session_created
            ON chat_turns(session_id, created_at)
        """)

    def _create_telegram_actions_table(self, conn: sqlite3.Connection) -> None:
        """Migration 14: Telegram cards, the action log, and content drafts."""
        from telegram_actions import apply_schema

        apply_schema(conn)

    def _create_desk_settings_table(self, conn: sqlite3.Connection) -> None:
        """Migration 13: Mail window, research queries, and the ICP seed list."""
        from desk_settings import _create

        _create(conn)

    def _create_billers_table(self, conn: sqlite3.Connection) -> None:
        """Migration 12: Domains whose mail is always checked for a bill or subscription."""
        from billers import SEEDED_BILLERS

        conn.execute("""
            CREATE TABLE IF NOT EXISTS billers (
                domain TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'desk'
            )
        """)
        now = datetime.now(timezone.utc).isoformat()
        for domain, name, kind in SEEDED_BILLERS:
            conn.execute(
                """
                INSERT OR IGNORE INTO billers
                    (domain, display_name, kind, created_at, created_by)
                VALUES (?, ?, ?, ?, 'seed')
                """,
                (domain, name, kind, now),
            )

    def _create_bill_suppressions_table(self, conn: sqlite3.Connection) -> None:
        """Migration 11: Learned/seeded false-positive guards for bill detection."""
        from bill_feedback import SEEDED_SUPPRESS_DOMAINS

        conn.execute("""
            CREATE TABLE IF NOT EXISTS bill_suppressions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_type TEXT NOT NULL,
                match_value TEXT NOT NULL,
                reason TEXT,
                source_action_id TEXT,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'desk',
                UNIQUE(match_type, match_value)
            )
        """)
        now = datetime.now(timezone.utc).isoformat()
        for domain in SEEDED_SUPPRESS_DOMAINS:
            conn.execute(
                """
                INSERT OR IGNORE INTO bill_suppressions
                    (match_type, match_value, reason, source_action_id, created_at, created_by)
                VALUES ('sender_domain', ?, ?, NULL, ?, 'seed')
                """,
                (domain.lower(), "Seeded newsletter/domain false-positive guard", now),
            )


def migrate_database(db_path: str = "khursheed.db") -> None:
    """Run database migrations"""
    migrations = DatabaseMigrations(db_path)
    migrations.run_all_migrations()
    print("✓ All database migrations completed successfully")


if __name__ == "__main__":
    migrate_database()