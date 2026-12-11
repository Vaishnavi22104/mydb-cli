#!/usr/bin/env python
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from typing import List, Optional, Tuple

import click
import mysql.connector
import pandas as pd
from mysql.connector import Error as MySQLError
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
from tabulate import tabulate

from history_manager import HistoryManager


def _quote_ident(name: str) -> str:
    """Safely quote a SQL identifier with backticks."""
    return f"`{name.replace('`', '``')}`"


def _strip_sql_comments(sql: str) -> str:
    """Remove -- single-line and /* ... */ block SQL comments."""
    sql = re.sub(r'/\*.*?\*/', '', sql, flags=re.DOTALL)
    lines = []
    for line in sql.splitlines():
        stripped = line.lstrip()
        if stripped.startswith('--'):
            continue
        lines.append(line)
    return '\n'.join(lines)


def _split_sql_statements(sql: str) -> List[str]:
    """Split SQL text into non-empty executable statements."""
    cleaned = _strip_sql_comments(sql)
    statements = []
    for stmt in cleaned.split(';'):
        stmt = stmt.strip()
        if stmt:
            statements.append(stmt)
    return statements


class MigrationManager:
    def __init__(self, config_path='.mydb/migrations.json'):
        self.config_path = config_path
        self.migrations = self._load_migrations()

    def _load_migrations(self):
        if not os.path.exists(self.config_path):
            parent = os.path.dirname(self.config_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            return {}
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_migrations(self):
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.config_path, 'w', encoding='utf-8') as f:
            json.dump(self.migrations, f, indent=4)

    def create_migration(self, name, description, branch):
        migration_number = self._get_next_migration_number(branch)
        timestamp = datetime.now().isoformat()

        migration = {
            "number": migration_number,
            "name": name,
            "description": description,
            "branch": branch,
            "status": "pending",
            "created_at": timestamp,
            "applied_at": None
        }

        if branch not in self.migrations:
            self.migrations[branch] = []
        self.migrations[branch].append(migration)
        self._save_migrations()

        return migration_number

    def _get_next_migration_number(self, branch):
        if branch not in self.migrations or not self.migrations[branch]:
            return 1
        return max(m["number"] for m in self.migrations[branch]) + 1

    def apply_migration(self, migration_number, branch):
        for migration in self.migrations.get(branch, []):
            if migration["number"] == migration_number:
                migration["status"] = "applied"
                migration["applied_at"] = datetime.now().isoformat()
                self._save_migrations()
                return True
        return False

    def rollback_migration(self, migration_number, branch):
        for migration in self.migrations.get(branch, []):
            if migration["number"] == migration_number:
                migration["status"] = "rolled_back"
                migration["applied_at"] = None
                self._save_migrations()
                return True
        return False

    def get_migration_status(self, branch):
        return self.migrations.get(branch, [])

    def get_current_migration(self, branch):
        applied_migrations = [m for m in self.migrations.get(branch, []) if m["status"] == "applied"]
        if not applied_migrations:
            return -1
        return max(m["number"] for m in applied_migrations)


class DatabaseManager:
    def __init__(self, config_path='.mydb/config.json', config=None):
        self.config_path = config_path
        self.config = config or self._load_config()
        self.connection = None
        self.history_manager = HistoryManager()
        self.migration_manager = MigrationManager()

    def _is_sqlite(self) -> bool:
        """Return True if configured to use the local SQLite engine."""
        return self.config.get('engine', 'mysql').lower() == 'sqlite'

    def _get_branch_db_name(self, branch: Optional[str] = None) -> str:
        """Get the database name for a given branch (or current branch)."""
        target_branch = branch or self.config['current_branch']
        base_db = self.config['connection']['database']
        if target_branch == 'main':
            return base_db
        return f"{base_db}_{target_branch}"

    def _get_sqlite_db_path(self, branch: Optional[str] = None) -> str:
        """Get the SQLite file path for a branch."""
        sqlite_dir = self.config.get('sqlite_dir', '.mydb/databases')
        os.makedirs(sqlite_dir, exist_ok=True)
        db_name = self._get_branch_db_name(branch)
        return os.path.join(sqlite_dir, f"{db_name}.db")

    def _load_config(self):
        """Load configuration from JSON file."""
        if not os.path.exists(self.config_path):
            return self._create_default_config()

        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
        except (json.JSONDecodeError, OSError):
            return self._create_default_config()

        if not config or 'connection' not in config:
            return self._create_default_config()

        if 'current_branch' not in config:
            config['current_branch'] = 'main'
        if 'branches' not in config or not config['branches']:
            config['branches'] = {
                'main': {
                    'created_at': datetime.now().isoformat(),
                    'last_accessed': datetime.now().isoformat()
                }
            }

        if 'auth_plugin' not in config['connection']:
            config['connection']['auth_plugin'] = 'mysql_native_password'
            with open(self.config_path, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=4)

        return config

    def _create_default_config(self):
        """Create and save a default configuration (local SQLite by default)."""
        now = datetime.now().isoformat()
        default_config = {
            'engine': 'sqlite',
            'sqlite_dir': '.mydb/databases',
            'current_branch': 'main',
            'branches': {
                'main': {
                    'created_at': now,
                    'last_accessed': now
                }
            },
            'connection': {
                'user': 'root',
                'password': '',
                'host': 'localhost',
                'port': 3306,
                'database': 'mydb',
                'auth_plugin': 'mysql_native_password'
            }
        }
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.config_path, 'w', encoding='utf-8') as f:
            json.dump(default_config, f, indent=4)
        click.echo(f"Default configuration created at {self.config_path} (engine: sqlite)")
        click.echo("Use 'mydb-cli setup-mysql' or edit .mydb/config.json to switch to a MySQL server.")
        return default_config

    def _save_config(self):
        """Save current configuration to JSON file."""
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.config_path, 'w', encoding='utf-8') as f:
            json.dump(self.config, f, indent=4)

    def _close_connection(self):
        """Safely close active database connection."""
        if not self.connection:
            return
        try:
            if self._is_sqlite():
                self.connection.close()
            elif self.connection.is_connected():
                self.connection.close()
        except Exception:
            pass
        finally:
            self.connection = None

    def connect(self, branch: Optional[str] = None):
        """Create database connection for the configured engine."""
        self._close_connection()
        if self._is_sqlite():
            try:
                db_path = self._get_sqlite_db_path(branch)
                self.connection = sqlite3.connect(db_path)
                return True
            except sqlite3.Error as e:
                click.echo(f"Error connecting to SQLite database: {e}")
                self.connection = None
                return False

        try:
            conn_params = dict(self.config['connection'])
            if branch and branch != 'main':
                conn_params['database'] = self._get_branch_db_name(branch)
            self.connection = mysql.connector.connect(**conn_params)
            return self.connection.is_connected()
        except MySQLError as e:
            click.echo(f"Error connecting to MySQL database: {e}")
            self.connection = None
            return False

    def _use_branch_db(self, cursor, branch: Optional[str] = None):
        """Select the branch database on MySQL (no-op on SQLite since each branch is a file)."""
        if not self._is_sqlite():
            db_name = self._get_branch_db_name(branch)
            cursor.execute(f"USE {_quote_ident(db_name)}")

    def _list_tables_on_cursor(self, cursor) -> List[str]:
        """Return list of table names from an open cursor on the active branch."""
        if self._is_sqlite():
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            return [row[0] for row in cursor.fetchall()]

        cursor.execute("SHOW TABLES")
        tables = []
        for row in cursor.fetchall():
            name = row[0]
            if isinstance(name, (bytes, bytearray)):
                name = name.decode('utf-8')
            tables.append(name)
        return tables

    def _describe_table_on_cursor(self, cursor, table_name: str) -> List[dict]:
        """Return column metadata dicts for a table."""
        if self._is_sqlite():
            cursor.execute(f"PRAGMA table_info({_quote_ident(table_name)})")
            rows = cursor.fetchall()
            if not rows:
                return []
            return [
                {
                    'Field': col[1],
                    'Type': col[2] or 'TEXT',
                    'Null': 'NO' if col[3] else 'YES',
                    'Key': 'PRI' if col[5] else '',
                    'Default': col[4],
                    'Extra': ''
                }
                for col in rows
            ]

        cursor.execute(f"DESCRIBE {_quote_ident(table_name)}")
        columns = cursor.fetchall()
        return [
            {
                'Field': col[0],
                'Type': col[1].decode('utf-8') if isinstance(col[1], (bytes, bytearray)) else col[1],
                'Null': col[2],
                'Key': col[3],
                'Default': col[4],
                'Extra': col[5]
            }
            for col in columns
        ]

    def get_tables(self, branch: Optional[str] = None) -> List[str]:
        """Return list of table names in the given (or current) branch."""
        cursor = None
        try:
            if not self.connect(branch=branch):
                return []
            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)
            return self._list_tables_on_cursor(cursor)
        except Exception:
            return []
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def setup_sqlite(self, database: str = 'mydb'):
        """Configure MyDB to use zero-config local SQLite databases."""
        self.config['engine'] = 'sqlite'
        self.config['sqlite_dir'] = self.config.get('sqlite_dir', '.mydb/databases')
        self.config['connection']['database'] = database
        self._save_config()
        if self.connect():
            self._close_connection()
            click.echo(f"Configured MyDB to use local SQLite in '{self.config['sqlite_dir']}' (database: {database}).")
            return True
        return False

    def setup_mysql(self, host: str, port: int, user: str, password: str, database: str):
        """Configure MyDB to use a MySQL server and test the connection."""
        new_conn = {
            'host': host,
            'port': port,
            'user': user,
            'password': password,
            'database': database,
            'auth_plugin': 'mysql_native_password'
        }
        temp_config = dict(self.config)
        temp_config['engine'] = 'mysql'
        temp_config['connection'] = new_conn
        temp_manager = DatabaseManager(config_path=self.config_path, config=temp_config)
        if temp_manager.connect():
            temp_manager._close_connection()
            self.config['engine'] = 'mysql'
            self.config['connection'] = new_conn
            self._save_config()
            click.echo(f"Successfully configured MySQL connection to '{database}' on {host}:{port}.")
            return True
        click.echo("Failed to connect to MySQL with the provided credentials. Configuration not updated.")
        return False

    def see_databases(self):
        """List all configured databases."""
        databases = self.config.get('databases', {})
        if not databases:
            click.echo("No saved external databases configured.")
            click.echo(
                f"Active configuration -> Engine: {self.config.get('engine', 'mysql')}, "
                f"Database: {self.config['connection']['database']}"
            )
            return

        headers = ['Name', 'Host', 'Database']
        data = [[name, db.get('host', 'local'), db['database']] for name, db in databases.items()]
        click.echo(tabulate(data, headers=headers, tablefmt='grid'))

    def connect_database(self, name, host, user, password, database, port=3306):
        """Connect to a new MySQL database and save its configuration."""
        new_config = {
            'engine': 'mysql',
            'connection': {
                'host': host,
                'port': port,
                'user': user,
                'password': password,
                'database': database,
                'auth_plugin': 'mysql_native_password'
            }
        }

        temp_manager = DatabaseManager(config_path=self.config_path, config=new_config)
        if temp_manager.connect():
            temp_manager._close_connection()
            if 'databases' not in self.config:
                self.config['databases'] = {}
            if 'mydb' not in self.config['databases']:
                self.config['databases']['mydb'] = dict(self.config['connection'])
            self.config['databases'][name] = new_config['connection']
            self._save_config()
            click.echo(f"Successfully connected and saved database '{name}'.")
            return True
        else:
            click.echo("Failed to connect to the database. Configuration not saved.")
            return False

    def reach_home(self):
        """Connect back to the default mydb database."""
        home_config = self.config.get('databases', {}).get('mydb')
        if home_config:
            self.config['connection'] = home_config
            self._save_config()
            if self.connect():
                self._close_connection()
                click.echo("Successfully connected back to mydb database.")
                return True
            else:
                click.echo("Failed to connect to mydb database.")
                return False
        else:
            click.echo("Default mydb database not configured in saved databases.")
            return False

    def create_branch(self, branch_name):
        """Create a new branch from the current branch."""
        if not re.match(r'^[A-Za-z0-9_-]+$', branch_name):
            click.echo("Branch name may only contain letters, numbers, underscores, and hyphens.")
            return False

        if branch_name in self.config['branches']:
            self.history_manager.add_entry(
                command='create_branch',
                details=f"Failed to create branch '{branch_name}' - branch already exists",
                status='failed'
            )
            click.echo(f"Branch '{branch_name}' already exists!")
            return False

        cursor = None
        try:
            current_branch = self.config['current_branch']

            if self._is_sqlite():
                src_path = self._get_sqlite_db_path(current_branch)
                dst_path = self._get_sqlite_db_path(branch_name)
                if not os.path.exists(src_path):
                    # Initialize source DB file if it hasn't been opened yet
                    sqlite3.connect(src_path).close()
                src_conn = sqlite3.connect(src_path)
                dst_conn = sqlite3.connect(dst_path)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    src_conn.close()
                    dst_conn.close()
            else:
                if not self.connect():
                    return False

                cursor = self.connection.cursor()
                new_db_name = self._get_branch_db_name(branch_name)
                current_db_name = self._get_branch_db_name(current_branch)

                cursor.execute(f"CREATE DATABASE {_quote_ident(new_db_name)}")
                cursor.execute(f"SHOW TABLES FROM {_quote_ident(current_db_name)}")
                tables = cursor.fetchall()

                for (table_name,) in tables:
                    if isinstance(table_name, (bytes, bytearray)):
                        table_name = table_name.decode('utf-8')
                    q_table = _quote_ident(table_name)
                    q_new_db = _quote_ident(new_db_name)
                    q_cur_db = _quote_ident(current_db_name)
                    cursor.execute(f"CREATE TABLE {q_new_db}.{q_table} LIKE {q_cur_db}.{q_table}")
                    cursor.execute(f"INSERT INTO {q_new_db}.{q_table} SELECT * FROM {q_cur_db}.{q_table}")
                self.connection.commit()

            now = datetime.now().isoformat()
            self.config['branches'][branch_name] = {
                'created_at': now,
                'last_accessed': now,
                'created_from': current_branch
            }
            self._save_config()

            click.echo(f"Successfully created branch '{branch_name}' from '{current_branch}'")
            self.history_manager.add_entry(
                command='create_branch',
                details=f"Successfully created branch '{branch_name}' from '{current_branch}'",
                status='success'
            )
            return True

        except Exception as e:
            self.history_manager.add_entry(
                command='create_branch',
                details=f"Failed to create branch '{branch_name}' - {str(e)}",
                status='failed',
                error=str(e)
            )
            click.echo(f"Error creating branch: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def switch_branch(self, branch_name):
        """Switch to a different branch."""
        if branch_name not in self.config['branches']:
            self.history_manager.add_entry(
                command='switch_branch',
                details=f"Failed to switch branch '{branch_name}' - branch does not exist",
                status='failed'
            )
            click.echo(f"Branch '{branch_name}' does not exist!")
            return False

        try:
            self.config['current_branch'] = branch_name
            self.config['branches'][branch_name]['last_accessed'] = datetime.now().isoformat()
            self._save_config()

            click.echo(f"Switched to branch '{branch_name}'")
            self.history_manager.add_entry(
                command='switch_branch',
                details=f"Successfully switched to branch '{branch_name}'",
                status='success'
            )
            return True

        except Exception as e:
            self.history_manager.add_entry(
                command='switch_branch',
                details=f"Failed to switch branch '{branch_name}' - {str(e)}",
                status='failed',
                error=str(e)
            )
            click.echo(f"Error switching branch: {e}")
            return False

    def delete_branch(self, branch_name):
        """Delete a branch."""
        if branch_name not in self.config['branches']:
            click.echo(f"Branch '{branch_name}' does not exist!")
            return False

        if branch_name == 'main':
            click.echo("Cannot delete 'main' branch!")
            return False

        if branch_name == self.config['current_branch']:
            click.echo("Cannot delete current branch!")
            return False

        cursor = None
        try:
            if self._is_sqlite():
                self._close_connection()
                db_path = self._get_sqlite_db_path(branch_name)
                if os.path.exists(db_path):
                    os.remove(db_path)
            else:
                if not self.connect():
                    return False
                cursor = self.connection.cursor()
                db_name = self._get_branch_db_name(branch_name)
                cursor.execute(f"DROP DATABASE IF EXISTS {_quote_ident(db_name)}")

            del self.config['branches'][branch_name]
            self._save_config()

            self.history_manager.add_entry(
                command='delete_branch',
                details=f"Deleted branch '{branch_name}'",
                status='success'
            )
            click.echo(f"Successfully deleted branch '{branch_name}'")
            return True

        except Exception as e:
            self.history_manager.add_entry(
                command='delete_branch',
                details=f"Failed to delete branch '{branch_name}'",
                status='failed',
                error=str(e)
            )
            click.echo(f"Error deleting branch: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def list_branches(self):
        """List all branches."""
        click.echo("\nAvailable branches:")
        click.echo("================")

        for branch_name, branch_info in self.config['branches'].items():
            current = "*" if branch_name == self.config['current_branch'] else " "
            created_at = datetime.fromisoformat(branch_info['created_at']).strftime("%Y-%m-%d %H:%M:%S")
            click.echo(f"{current} {branch_name} (created: {created_at})")

    def create_table(self, table_name: str, columns: List[str]):
        """Create a new table in the current branch."""
        cursor = None
        try:
            if not self.connect(branch=self.config['current_branch']):
                return False

            cursor = self.connection.cursor()
            current_branch = self.config['current_branch']
            self._use_branch_db(cursor, current_branch)

            create_table_sql = f"CREATE TABLE {_quote_ident(table_name)} ({', '.join(columns)})"
            cursor.execute(create_table_sql)
            self.connection.commit()

            self.history_manager.add_entry(
                command='create_table',
                details=f"Created table '{table_name}' in branch '{current_branch}'",
                status='success'
            )
            click.echo(f"Successfully created table '{table_name}' in branch '{current_branch}'")
            return True

        except Exception as e:
            self.history_manager.add_entry(
                command='create_table',
                details=f"Failed to create table '{table_name}'",
                status='failed',
                error=str(e)
            )
            click.echo(f"Error creating table: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def list_tables(self):
        """List all tables in the current branch."""
        cursor = None
        try:
            current_branch = self.config['current_branch']
            if not self.connect(branch=current_branch):
                return False

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, current_branch)
            tables = self._list_tables_on_cursor(cursor)

            if not tables:
                click.echo(f"No tables found in branch '{current_branch}'")
                return True

            table_info = []
            for table_name in tables:
                cursor.execute(f"SELECT COUNT(*) FROM {_quote_ident(table_name)}")
                row_count = cursor.fetchone()[0]
                table_info.append([table_name, row_count])

            click.echo(f"\nTables in branch '{current_branch}':")
            click.echo(tabulate(table_info, headers=['Table Name', 'Row Count'], tablefmt='grid'))
            return True

        except Exception as e:
            click.echo(f"Error listing tables: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def describe_table(self, table_name):
        """Return detailed column information about a specific table as a DataFrame."""
        cursor = None
        try:
            current_branch = self.config['current_branch']
            if not self.connect(branch=current_branch):
                return None

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, current_branch)
            column_info = self._describe_table_on_cursor(cursor, table_name)

            if not column_info:
                return None

            return pd.DataFrame(column_info)

        except Exception as e:
            click.echo(f"Error describing table: {e}")
            return None
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def drop_table(self, table_name: str):
        """Drop a table from the current branch."""
        cursor = None
        try:
            current_branch = self.config['current_branch']
            if not self.connect(branch=current_branch):
                return False

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, current_branch)
            cursor.execute(f"DROP TABLE {_quote_ident(table_name)}")
            self.connection.commit()

            self.history_manager.add_entry(
                command='drop_table',
                details=f"Dropped table '{table_name}' from branch '{current_branch}'",
                status='success'
            )
            click.echo(f"Successfully dropped table '{table_name}' from branch '{current_branch}'")
            return True

        except Exception as e:
            self.history_manager.add_entry(
                command='drop_table',
                details=f"Failed to drop table '{table_name}'",
                status='failed',
                error=str(e)
            )
            click.echo(f"Error dropping table: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def _init_branch_migrations(self, branch_name):
        """Initialize migrations directory structure for a branch."""
        branch_migrations_dir = os.path.join("migrations", branch_name)
        os.makedirs(branch_migrations_dir, exist_ok=True)
        return branch_migrations_dir

    def create_schema_migrations_table(self, branch_name=None):
        """Create branch-specific schema_migrations table with proper structure."""
        cursor = None
        try:
            branch = branch_name or self.config['current_branch']
            if not self.connect(branch=branch):
                return False

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)
            db_name = self._get_branch_db_name(branch)

            cursor.execute("DROP TABLE IF EXISTS schema_migrations")
            if self._is_sqlite():
                cursor.execute("""
                    CREATE TABLE schema_migrations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        migration_number INTEGER NOT NULL,
                        migration_name TEXT,
                        description TEXT,
                        branch_name TEXT NOT NULL,
                        parent_branch TEXT,
                        parent_migration_number INTEGER,
                        status TEXT DEFAULT 'pending',
                        applied_at TIMESTAMP NULL,
                        error_message TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (migration_number, branch_name)
                    )
                """)
            else:
                cursor.execute("""
                    CREATE TABLE schema_migrations (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        migration_number INT NOT NULL,
                        migration_name VARCHAR(255),
                        description TEXT,
                        branch_name VARCHAR(255) NOT NULL,
                        parent_branch VARCHAR(255),
                        parent_migration_number INT,
                        status ENUM('pending', 'applied', 'failed', 'rolled_back') DEFAULT 'pending',
                        applied_at TIMESTAMP NULL,
                        error_message TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY unique_migration (migration_number, branch_name)
                    )
                """)

            self.connection.commit()
            click.echo(f"Successfully created schema_migrations table in database '{db_name}'")
            return True

        except Exception as e:
            click.echo(f"Error creating schema_migrations table: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def get_next_migration_number(self, branch_name=None):
        """Get the next migration number for a specific branch."""
        branch = branch_name or self.config['current_branch']
        branch_migrations_dir = os.path.join("migrations", branch)

        if not os.path.exists(branch_migrations_dir):
            os.makedirs(branch_migrations_dir, exist_ok=True)
            return 0

        existing_migrations = [
            d for d in os.listdir(branch_migrations_dir)
            if os.path.isdir(os.path.join(branch_migrations_dir, d))
        ]

        if not existing_migrations:
            return 0

        migration_numbers = [
            int(m.split('_')[0]) for m in existing_migrations if m.split('_')[0].isdigit()
        ]
        return max(migration_numbers) + 1 if migration_numbers else 0

    def create_migration(self, name, description=None):
        """Create a new migration for the current branch."""
        try:
            branch = self.config['current_branch']
            migration_number = self.get_next_migration_number(branch)

            if migration_number is None:
                return False

            branch_dir = self._init_branch_migrations(branch)
            migration_dir = os.path.join(branch_dir, f"{migration_number:04d}_{name}")
            os.makedirs(migration_dir, exist_ok=True)

            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")

            for file_name in ['up.sql', 'down.sql']:
                with open(os.path.join(migration_dir, file_name), "w", encoding='utf-8') as f:
                    f.write(f"-- Migration: {name}\n")
                    f.write(f"-- Created at: {datetime.now().isoformat()}\n")
                    f.write(f"-- Branch: {branch}\n")
                    f.write(f"-- {file_name.split('.')[0].capitalize()} Migration\n\n")

            parent_branch = self.config['branches'][branch].get('created_from')
            parent_migration_number = self._get_parent_branch_migration_number(branch)

            migration_data = {
                "migration_number": migration_number,
                "name": name,
                "description": description,
                "branch": branch,
                "created_at": timestamp,
                "parent_branch": parent_branch,
                "parent_migration_number": parent_migration_number,
                "status": "pending",
                "applied_at": None
            }

            if branch not in self.migration_manager.migrations:
                self.migration_manager.migrations[branch] = []
            self.migration_manager.migrations[branch].append(migration_data)
            self.migration_manager._save_migrations()

            with open(os.path.join(migration_dir, "metadata.json"), "w", encoding='utf-8') as f:
                json.dump(migration_data, f, indent=4)

            self.history_manager.add_entry(
                command='create_migration',
                details=f"Created migration {migration_number:04d}_{name} in branch '{branch}'",
                status='success'
            )
            click.echo(f"Created migration {migration_number:04d}_{name} in branch '{branch}'")
            return True

        except Exception as e:
            click.echo(f"Error creating migration: {e}")
            return False

    def apply_migration(self, migration_number=None, branch_name=None) -> Tuple[bool, List[str]]:
        """Apply a pending or specified migration."""
        cursor = None
        branch = branch_name or self.config['current_branch']
        try:
            if not self.connect(branch=branch):
                return False, []

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)

            branch_migrations = self.migration_manager.migrations.get(branch, [])
            if migration_number is None:
                pending_migrations = [
                    m for m in branch_migrations
                    if m['status'] in ('pending', 'rolled_back')
                ]
                if not pending_migrations:
                    click.echo(f"No pending migrations for branch '{branch}'")
                    return False, []

                migration = pending_migrations[0]
                migration_number = migration['migration_number']
                migration_name = migration['name']
                click.echo(f"Applying migration {migration_number:04d}_{migration_name}")
            else:
                migration = next(
                    (m for m in branch_migrations if m['migration_number'] == migration_number),
                    None
                )
                if not migration:
                    click.echo(f"Migration {migration_number:04d} not found in branch '{branch}'")
                    return False, []
                if migration['status'] == 'applied':
                    click.echo(f"Migration {migration_number:04d} is already applied")
                    return False, []

            migration_files = self._get_migration_files(branch, migration_number)
            if not migration_files:
                return False, []

            with open(migration_files['up'], 'r', encoding='utf-8') as f:
                sql = f.read()

            statements = _split_sql_statements(sql)
            executed_queries = []

            if not self._is_sqlite():
                cursor.execute("START TRANSACTION")

            for statement in statements:
                cursor.execute(statement)
                executed_queries.append(statement)

            migration['status'] = 'applied'
            migration['applied_at'] = datetime.now().isoformat()
            migration.pop('error_message', None)
            self.migration_manager._save_migrations()

            self.connection.commit()
            click.echo(f"Successfully applied migration {migration_number:04d} in branch '{branch}'")
            return True, executed_queries

        except Exception as e:
            if self.connection:
                try:
                    self.connection.rollback()
                except Exception:
                    pass
            if migration_number is not None:
                for m in self.migration_manager.migrations.get(branch, []):
                    if m['migration_number'] == migration_number:
                        m['status'] = 'failed'
                        m['error_message'] = str(e)
                        break
                self.migration_manager._save_migrations()
            click.echo(f"Error applying migration {migration_number}: {e}")
            return False, []

        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def _get_migration_files(self, branch, migration_number):
        """Get migration files for a specific branch and migration number."""
        branch_dir = os.path.join("migrations", branch)
        if not os.path.exists(branch_dir):
            click.echo(f"No migrations directory for branch '{branch}'")
            return None

        migration_dirs = [
            d for d in os.listdir(branch_dir)
            if d.startswith(f"{migration_number:04d}_")
        ]

        if not migration_dirs:
            click.echo(f"Migration {migration_number:04d} not found in branch '{branch}'")
            return None

        migration_dir = os.path.join(branch_dir, migration_dirs[0])
        return {
            'up': os.path.join(migration_dir, "up.sql"),
            'down': os.path.join(migration_dir, "down.sql"),
            'metadata': os.path.join(migration_dir, "metadata.json")
        }

    def migration_status(self, branch_name=None):
        """Get detailed migration status for a branch, including current state."""
        try:
            if not self.connect(branch=branch_name or self.config['current_branch']):
                return False, "Failed to connect to the database.", None
            self._close_connection()

            branch = branch_name or self.config['current_branch']
            migrations = self.migration_manager.migrations.get(branch, [])

            if not migrations:
                return True, f"No migrations found for branch '{branch}'", None

            current_migration = max(
                (m for m in migrations if m['status'] == 'applied'),
                key=lambda x: x['migration_number'],
                default=None
            )

            table_data = [[
                f"{m['migration_number']:04d}",
                m['name'] or 'unnamed',
                m['status'],
                m['applied_at'] or 'N/A',
                (m.get('error_message', '')[:50] + '...')
                if m.get('error_message') and len(m.get('error_message')) > 50
                else (m.get('error_message') or 'N/A')
            ] for m in migrations]

            return True, table_data, current_migration

        except Exception as e:
            return False, f"Error getting migration status: {str(e)}", None

    def _get_parent_branch_migration_number(self, branch):
        """Get the last migration number from parent branch when this branch was created."""
        parent_branch = self.config['branches'][branch].get('created_from')
        if not parent_branch:
            return 0

        branch_created_at = datetime.fromisoformat(self.config['branches'][branch]['created_at'])
        parent_migrations = self.migration_manager.migrations.get(parent_branch, [])

        applied_migrations = [
            m for m in parent_migrations
            if m['status'] == 'applied'
            and m.get('applied_at')
            and datetime.fromisoformat(m['applied_at']) <= branch_created_at
        ]

        if not applied_migrations:
            return 0

        return max(m['migration_number'] for m in applied_migrations)

    def get_current_migration(self):
        """Get the number of the last applied migration in current branch."""
        branch = self.config['current_branch']
        migrations = self.migration_manager.migrations.get(branch, [])

        applied_migrations = [m for m in migrations if m['status'] == 'applied']
        if not applied_migrations:
            return -1

        return max(m['migration_number'] for m in applied_migrations)

    def rollback_migration(self, migration_number) -> Tuple[bool, List[str]]:
        """Rollback a specific migration."""
        cursor = None
        try:
            branch = self.config['current_branch']

            migration = next(
                (m for m in self.migration_manager.migrations.get(branch, [])
                 if m['migration_number'] == migration_number),
                None
            )

            if not migration or migration['status'] != 'applied':
                click.echo(f"Migration {migration_number:04d} is not applied or doesn't exist")
                return False, []

            migration_files = self._get_migration_files(branch, migration_number)
            if not migration_files:
                return False, []

            if not self.connect(branch=branch):
                return False, []

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)

            with open(migration_files['down'], 'r', encoding='utf-8') as f:
                sql = f.read()

            statements = _split_sql_statements(sql)
            executed_queries = []

            if not self._is_sqlite():
                cursor.execute("START TRANSACTION")

            for statement in statements:
                cursor.execute(statement)
                executed_queries.append(statement)

            migration['status'] = 'rolled_back'
            migration['applied_at'] = None
            self.migration_manager._save_migrations()

            self.connection.commit()
            click.echo(f"Successfully rolled back migration {migration_number:04d}")
            return True, executed_queries

        except Exception as e:
            if self.connection:
                try:
                    self.connection.rollback()
                except Exception:
                    pass
            click.echo(f"Error rolling back migration: {e}")
            return False, []

        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def migrate_up(self):
        current_migration = self.get_current_migration()
        next_migration = current_migration + 1
        return self.apply_migration(next_migration)

    def migrate_down(self):
        current_migration = self.get_current_migration()
        if current_migration >= 0:
            return self.rollback_migration(current_migration)
        click.echo("No applied migrations to roll back.")
        return False, []

    def _get_parent_branch_pending_migrations(self, branch):
        """Get pending migrations from source branch that need to be applied to current branch."""
        try:
            source_created_at = datetime.fromisoformat(self.config['branches'][branch]['created_at'])
            target_branch = self.config['current_branch']

            source_lineage = self._get_branch_lineage(branch)
            target_lineage = self._get_branch_lineage(target_branch)
            common_ancestor = next((ancestor for ancestor in source_lineage if ancestor in target_lineage), None)

            if not common_ancestor:
                click.echo("No common ancestor found between branches")
                return []

            source_migrations = self.migration_manager.migrations.get(branch, [])
            common_ancestor_migrations = self.migration_manager.migrations.get(common_ancestor, [])

            last_common_migration = max(
                (m for m in common_ancestor_migrations
                 if m['status'] == 'applied'
                 and m.get('applied_at')
                 and datetime.fromisoformat(m['applied_at']) <= source_created_at),
                key=lambda x: x['migration_number'],
                default=None
            )

            last_common_migration_number = last_common_migration['migration_number'] if last_common_migration else -1

            source_applied_migrations = [
                (m['migration_number'], m['name']) for m in source_migrations
                if m['status'] == 'applied' and m['migration_number'] > last_common_migration_number
            ]

            target_migrations = self.migration_manager.migrations.get(target_branch, [])
            applied_in_target = {m['migration_number'] for m in target_migrations if m['status'] == 'applied'}

            pending_migrations = [
                (num, name) for num, name in source_applied_migrations
                if num not in applied_in_target
            ]

            return pending_migrations

        except Exception as e:
            click.echo(f"Error checking source branch migrations: {e}")
            return []

    def _get_branch_lineage(self, branch_name):
        """Get the complete lineage of a branch back to main."""
        lineage = [branch_name]
        current = branch_name

        while current in self.config['branches']:
            parent = self.config['branches'][current].get('created_from')
            if not parent or parent == current:
                break
            lineage.append(parent)
            current = parent

        return lineage

    def _merge_branch_sqlite(self, source_branch: str, target_branch: str) -> Tuple[bool, str]:
        """Merge schema and rows from source_branch SQLite DB into target_branch SQLite DB."""
        source_path = self._get_sqlite_db_path(source_branch)
        target_path = self._get_sqlite_db_path(target_branch)

        if not os.path.exists(source_path):
            return True, f"No tables found in source branch '{source_branch}' to merge."

        src_conn = sqlite3.connect(source_path)
        dst_conn = sqlite3.connect(target_path)
        try:
            src_cur = src_conn.cursor()
            dst_cur = dst_conn.cursor()

            src_cur.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            src_tables = src_cur.fetchall()
            if not src_tables:
                return True, f"No tables found in source branch '{source_branch}' to merge."

            merged_tables = []
            for table_name, create_sql in src_tables:
                q_table = _quote_ident(table_name)
                dst_cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,)
                )
                if not dst_cur.fetchone():
                    if create_sql:
                        dst_cur.execute(create_sql)
                else:
                    src_cur.execute(f"PRAGMA table_info({q_table})")
                    src_cols = [(c[1], c[2] or 'TEXT') for c in src_cur.fetchall()]
                    dst_cur.execute(f"PRAGMA table_info({q_table})")
                    dst_col_names = {c[1] for c in dst_cur.fetchall()}
                    for col_name, col_type in src_cols:
                        if col_name not in dst_col_names:
                            dst_cur.execute(f"ALTER TABLE {q_table} ADD COLUMN {_quote_ident(col_name)} {col_type}")

                src_cur.execute(f"PRAGMA table_info({q_table})")
                col_names = [c[1] for c in src_cur.fetchall()]
                src_cur.execute(f"SELECT * FROM {q_table}")
                rows = src_cur.fetchall()
                if rows and col_names:
                    cols_str = ", ".join(_quote_ident(c) for c in col_names)
                    placeholders = ", ".join("?" for _ in col_names)
                    dst_cur.executemany(
                        f"INSERT OR REPLACE INTO {q_table} ({cols_str}) VALUES ({placeholders})",
                        rows
                    )
                merged_tables.append(table_name)

            dst_conn.commit()
            return True, f"Successfully merged contents of '{source_branch}' into '{target_branch}'. Merged tables: {', '.join(merged_tables)}"
        except Exception as e:
            dst_conn.rollback()
            return False, f"Error during merge: {str(e)}"
        finally:
            src_conn.close()
            dst_conn.close()

    def merge_branch(self, source_branch, target_branch):
        """Merge complete contents (schema + data) from source_branch into target_branch."""
        if source_branch not in self.config['branches']:
            return False, f"Source branch '{source_branch}' does not exist!"
        if target_branch not in self.config['branches']:
            return False, f"Target branch '{target_branch}' does not exist!"
        if source_branch == target_branch:
            return False, "Cannot merge a branch into itself!"

        if self._is_sqlite():
            success, message = self._merge_branch_sqlite(source_branch, target_branch)
            if success:
                self._merge_migration_history(source_branch, target_branch)
            return success, message

        cursor = None
        try:
            if not self.connect():
                return False, "Failed to connect to the database."

            cursor = self.connection.cursor()
            source_db = self._get_branch_db_name(source_branch)
            target_db = self._get_branch_db_name(target_branch)

            cursor.execute(f"USE {_quote_ident(source_db)}")
            tables = self._list_tables_on_cursor(cursor)

            if not tables:
                return True, f"No tables found in source branch '{source_branch}' to merge."

            merged_tables = []
            q_src_db = _quote_ident(source_db)
            q_dst_db = _quote_ident(target_db)
            for table in tables:
                q_table = _quote_ident(table)
                cursor.execute(f"USE {q_dst_db}")
                cursor.execute("SHOW TABLES LIKE %s", (table,))
                if not cursor.fetchone():
                    cursor.execute(f"CREATE TABLE {q_dst_db}.{q_table} LIKE {q_src_db}.{q_table}")
                else:
                    cursor.execute(f"SHOW COLUMNS FROM {q_src_db}.{q_table}")
                    source_columns = {
                        col[0]: col[1].decode('utf-8') if isinstance(col[1], (bytes, bytearray)) else col[1]
                        for col in cursor.fetchall()
                    }
                    cursor.execute(f"SHOW COLUMNS FROM {q_dst_db}.{q_table}")
                    target_columns = {
                        col[0]: col[1].decode('utf-8') if isinstance(col[1], (bytes, bytearray)) else col[1]
                        for col in cursor.fetchall()
                    }

                    for col_name, col_type in source_columns.items():
                        if col_name not in target_columns:
                            cursor.execute(
                                f"ALTER TABLE {q_dst_db}.{q_table} ADD COLUMN {_quote_ident(col_name)} {col_type}"
                            )

                cursor.execute(f"SHOW COLUMNS FROM {q_src_db}.{q_table}")
                columns = [col[0] for col in cursor.fetchall()]
                columns_str = ", ".join(_quote_ident(col) for col in columns)
                update_str = ", ".join(f"{_quote_ident(col)}=VALUES({_quote_ident(col)})" for col in columns)

                merge_query = f"""
                    INSERT INTO {q_dst_db}.{q_table} ({columns_str})
                    SELECT {columns_str} FROM {q_src_db}.{q_table}
                    ON DUPLICATE KEY UPDATE {update_str}
                """
                cursor.execute(merge_query)
                merged_tables.append(table)

            self._merge_migration_history(source_branch, target_branch)
            self.connection.commit()
            return True, f"Successfully merged contents of '{source_branch}' into '{target_branch}'. Merged tables: {', '.join(merged_tables)}"

        except Exception as e:
            if self.connection:
                try:
                    self.connection.rollback()
                except Exception:
                    pass
            return False, f"Error during merge: {str(e)}"
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def _merge_migration_history(self, source_branch: str, target_branch: str):
        """Merge migration metadata entries from source branch to target branch."""
        source_migrations = self.migration_manager.migrations.get(source_branch, [])
        target_migrations = self.migration_manager.migrations.get(target_branch, [])
        max_target = max([tm['migration_number'] for tm in target_migrations] + [-1])
        new_migrations = [dict(m) for m in source_migrations if m['migration_number'] > max_target]
        target_migrations.extend(new_migrations)
        self.migration_manager.migrations[target_branch] = sorted(
            target_migrations, key=lambda x: x['migration_number']
        )
        self.migration_manager._save_migrations()

    def export_data(self, table_name, file_path=None, export_format='csv'):
        """Export data from a specific table to a CSV or PDF file."""
        cursor = None
        try:
            branch = self.config['current_branch']
            if not self.connect(branch=branch):
                return False, "Failed to connect to the database."

            if self._is_sqlite():
                self.connection.row_factory = sqlite3.Row
                cursor = self.connection.cursor()
            else:
                cursor = self.connection.cursor(dictionary=True)

            self._use_branch_db(cursor, branch)

            tables = self._list_tables_on_cursor(cursor)
            if table_name not in tables:
                return False, f"Table '{table_name}' does not exist in branch '{branch}'."

            cursor.execute(f"SELECT * FROM {_quote_ident(table_name)}")
            raw_rows = cursor.fetchall()
            rows = [dict(row) for row in raw_rows]

            if not rows:
                return False, f"No data found in table '{table_name}'."

            db_name = self._get_branch_db_name(branch)
            if not file_path:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                file_path = os.path.join("exports", f"{db_name}_{table_name}_{timestamp}.{export_format.lower()}")

            parent = os.path.dirname(file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)

            fmt = export_format.lower()
            if fmt == 'csv':
                df = pd.DataFrame(rows)
                df.to_csv(file_path, index=False, encoding='utf-8')
            elif fmt == 'pdf':
                pdf = SimpleDocTemplate(file_path, pagesize=letter)
                headers = list(rows[0].keys())
                table_data = [headers] + [[str(v) if v is not None else '' for v in row.values()] for row in rows]
                table = Table(table_data)
                style = TableStyle([
                    ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
                    ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                    ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                    ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                    ('FONTSIZE', (0, 0), (-1, 0), 12),
                    ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
                    ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
                    ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
                    ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                    ('FONTSIZE', (0, 1), (-1, -1), 10),
                    ('TOPPADDING', (0, 1), (-1, -1), 6),
                    ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
                    ('GRID', (0, 0), (-1, -1), 1, colors.black)
                ])
                table.setStyle(style)
                pdf.build([table])
            else:
                return False, f"Unsupported export format: {export_format}"

            return True, file_path

        except Exception as e:
            return False, f"Error exporting data: {str(e)}"
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def import_data(self, table_name, file_path, create_if_not_exists=False):
        """Import data from a CSV file into a specific table."""
        cursor = None
        try:
            if not os.path.exists(file_path):
                return False, f"File not found: {file_path}"

            branch = self.config['current_branch']
            if not self.connect(branch=branch):
                return False, "Failed to connect to the database."

            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)

            existing_tables = self._list_tables_on_cursor(cursor)
            table_exists = table_name in existing_tables

            if not table_exists:
                if not create_if_not_exists:
                    return False, f"Table '{table_name}' does not exist in branch '{branch}'."

                with open(file_path, 'r', encoding='utf-8-sig', newline='') as csvfile:
                    csv_reader = csv.reader(csvfile)
                    headers = next(csv_reader, None)
                    if not headers:
                        return False, "CSV file is empty or missing headers."
                    cols_def = ", ".join(f"{_quote_ident(h.strip())} TEXT" for h in headers)
                    cursor.execute(f"CREATE TABLE {_quote_ident(table_name)} ({cols_def})")
                self.connection.commit()
                click.echo(f"Created new table '{table_name}' based on CSV structure.")

            columns = [col['Field'] for col in self._describe_table_on_cursor(cursor, table_name)]
            placeholder = '?' if self._is_sqlite() else '%s'

            inserted_count = 0
            with open(file_path, 'r', encoding='utf-8-sig', newline='') as csvfile:
                csv_reader = csv.DictReader(csvfile)
                for row in csv_reader:
                    filtered_row = {k: v for k, v in row.items() if k in columns}
                    if not filtered_row:
                        continue
                    placeholders = ', '.join([placeholder] * len(filtered_row))
                    columns_str = ', '.join(_quote_ident(col) for col in filtered_row.keys())
                    sql = f"INSERT INTO {_quote_ident(table_name)} ({columns_str}) VALUES ({placeholders})"
                    cursor.execute(sql, list(filtered_row.values()))
                    inserted_count += 1

            self.connection.commit()
            return True, f"Successfully imported {inserted_count} row(s) into table '{table_name}'."

        except Exception as e:
            if self.connection:
                try:
                    self.connection.rollback()
                except Exception:
                    pass
            return False, f"Error importing data: {str(e)}"
        finally:
            if cursor:
                cursor.close()
            self._close_connection()

    def execute_query(self, sql_query: str):
        """Execute an arbitrary SQL query on the current branch and return (columns, rows, rowcount)."""
        cursor = None
        branch = self.config['current_branch']
        if not self.connect(branch=branch):
            raise RuntimeError("Failed to connect to database.")
        try:
            cursor = self.connection.cursor()
            self._use_branch_db(cursor, branch)
            cursor.execute(sql_query)
            if cursor.description:
                columns = [desc[0] for desc in cursor.description]
                rows = cursor.fetchall()
                return columns, rows, len(rows)
            self.connection.commit()
            return [], [], cursor.rowcount
        finally:
            if cursor:
                cursor.close()
            self._close_connection()


@click.group()
def cli():
    """mydb-cli: A SQL Database Management tool with Git-like Precision!"""
    pass


@cli.command()
@click.option("--engine", type=click.Choice(['sqlite', 'mysql'], case_sensitive=False), default='sqlite',
              help="Database engine to initialize (sqlite for zero-config local, mysql for MySQL server).")
@click.option("--database", default="mydb", help="Base database name.")
def init(engine, database):
    """Initialize MyDB configuration (defaults to local SQLite)."""
    db_manager = DatabaseManager()
    if engine.lower() == 'sqlite':
        db_manager.setup_sqlite(database=database)
    else:
        click.echo("Run 'mydb-cli setup-mysql' to configure and test your MySQL server connection.")


@cli.command(name="setup-mysql")
@click.option("--host", prompt="MySQL Host", default="localhost", help="MySQL server host")
@click.option("--port", prompt="MySQL Port", default=3306, type=int, help="MySQL server port")
@click.option("--user", prompt="MySQL User", default="root", help="MySQL username")
@click.option("--password", prompt="MySQL Password", hide_input=True, default="", help="MySQL password")
@click.option("--database", prompt="Database Name", default="mydb", help="Default MySQL database name")
def setup_mysql(host, port, user, password, database):
    """Configure MyDB to connect to a MySQL server."""
    db_manager = DatabaseManager()
    db_manager.setup_mysql(host, port, user, password, database)


@cli.command()
def status():
    """Check the status of the database connection and current branch."""
    db_manager = DatabaseManager()
    engine = db_manager.config.get('engine', 'mysql')
    connection_status = db_manager.connect()
    db_manager._close_connection()

    if connection_status:
        click.echo(f"Database connection is active! (Engine: {engine})")
        click.echo(f"Current branch: {db_manager.config['current_branch']}")
        db_manager.history_manager.add_entry(
            command='status',
            details=f"Checked status ({engine}). Connection active. Current branch: {db_manager.config['current_branch']}",
            status='success'
        )
    else:
        click.echo("Failed to connect to the database.")
        db_manager.history_manager.add_entry(
            command='status',
            details=f"Checked status ({engine}). Failed to connect to the database.",
            status='failed'
        )


@cli.command()
@click.option("--branch", prompt="Branch name", help="The name of the new branch to create.")
def create_branch(branch):
    """Create a new database branch."""
    db_manager = DatabaseManager()
    db_manager.create_branch(branch)


@cli.command()
@click.option("--branch", prompt="Branch name", help="The branch to switch to.")
def switch_branch(branch):
    """Switch to a different database branch."""
    db_manager = DatabaseManager()
    db_manager.switch_branch(branch)


@cli.command()
@click.option("--branch", prompt="Branch name", help="The branch to delete.")
def delete_branch(branch):
    """Delete a database branch."""
    db_manager = DatabaseManager()
    db_manager.delete_branch(branch)


@cli.command()
def list_branches():
    """List all available branches."""
    db_manager = DatabaseManager()
    db_manager.list_branches()


@cli.command()
@click.option("--name", prompt="Table name", help="The name of the table to create")
def create_table(name):
    """Create a new table in the current branch."""
    columns = []
    click.echo("Enter column definitions (press Enter on an empty line to finish):")
    click.echo("Format: column_name datatype [constraints]")
    click.echo("Example: id INTEGER PRIMARY KEY AUTOINCREMENT (SQLite) or id INT PRIMARY KEY AUTO_INCREMENT (MySQL)")

    while True:
        column = click.prompt("Column definition", default="", show_default=False)
        if not column:
            if columns:
                break
            click.echo("Please enter at least one column!")
            continue
        columns.append(column)

    db_manager = DatabaseManager()
    db_manager.create_table(name, columns)


@cli.command()
def list_tables():
    """List all tables in the current branch."""
    db_manager = DatabaseManager()
    db_manager.list_tables()


@cli.command()
@click.option("--name", prompt="Table name", help="The name of the table to describe")
def describe_table(name):
    """Show detailed information about a specific table."""
    db_manager = DatabaseManager()
    df = db_manager.describe_table(name)
    if df is None or df.empty:
        click.echo(f"Table '{name}' not found or has no columns in branch '{db_manager.config['current_branch']}'.")
        return
    click.echo(f"\nTable structure for '{name}':")
    click.echo(tabulate(df, headers='keys', tablefmt='grid', showindex=False))


@cli.command()
@click.option("--name", prompt="Table name", help="The name of the table to drop")
@click.confirmation_option(prompt="Are you sure you want to drop this table?")
def drop_table(name):
    """Drop a table from the current branch."""
    db_manager = DatabaseManager()
    db_manager.drop_table(name)


@cli.command()
def migrate_up():
    """Apply the next pending migration."""
    db_manager = DatabaseManager()
    success, executed_queries = db_manager.migrate_up()

    if success:
        queries_str = "\n".join(executed_queries)
        db_manager.history_manager.add_entry(
            command='migrate_up',
            details=f"Applied next pending migration in branch '{db_manager.config['current_branch']}'",
            status='success',
            error=f"Executed queries:\n{queries_str}" if queries_str else None
        )
    else:
        db_manager.history_manager.add_entry(
            command='migrate_up',
            details=f"Failed to apply next pending migration in branch '{db_manager.config['current_branch']}'",
            status='failed'
        )


@cli.command()
def migrate_down():
    """Rollback the last applied migration."""
    db_manager = DatabaseManager()
    success, executed_queries = db_manager.migrate_down()

    if success:
        queries_str = "\n".join(executed_queries)
        db_manager.history_manager.add_entry(
            command='migrate_down',
            details=f"Rolled back last applied migration in branch '{db_manager.config['current_branch']}'",
            status='success',
            error=f"Executed queries:\n{queries_str}" if queries_str else None
        )
    else:
        db_manager.history_manager.add_entry(
            command='migrate_down',
            details=f"Failed to roll back last applied migration in branch '{db_manager.config['current_branch']}'",
            status='failed'
        )


@cli.command()
@click.option("--name", prompt="Migration name", help="Name of the migration")
@click.option("--description", default="", help="Optional description of the migration")
def create_migration(name, description):
    """Create a new migration for the current branch."""
    db_manager = DatabaseManager()
    db_manager.create_migration(name, description)


@cli.command()
@click.option("--number", type=int, help="Specific migration number to apply")
def apply_migration(number):
    """Apply a specific or next pending migration."""
    db_manager = DatabaseManager()
    success, executed_queries = db_manager.apply_migration(migration_number=number)

    if success:
        queries_str = "\n".join(executed_queries)
        db_manager.history_manager.add_entry(
            command='apply_migration',
            details=f"Applied migration {number if number is not None else 'next pending'} in branch '{db_manager.config['current_branch']}'",
            status='success',
            error=f"Executed queries:\n{queries_str}" if queries_str else None
        )
    else:
        db_manager.history_manager.add_entry(
            command='apply_migration',
            details=f"Failed to apply migration {number if number is not None else 'next pending'} in branch '{db_manager.config['current_branch']}'",
            status='failed'
        )


@cli.command()
def migration_status():
    """Show status of all migrations in current branch."""
    db_manager = DatabaseManager()
    success, result, current_migration = db_manager.migration_status()

    if success:
        if isinstance(result, str):
            click.echo(result)
        else:
            headers = ['Number', 'Name', 'Status', 'Applied At', 'Error']
            click.echo(f"\nMigration Status for branch '{db_manager.config['current_branch']}':")
            click.echo(tabulate(result, headers=headers, tablefmt='grid'))

            if current_migration:
                click.echo(f"\nCurrent Migration State: {current_migration['migration_number']:04d} - {current_migration['name']}")
            else:
                click.echo("\nCurrent Migration State: No migrations applied yet")

        db_manager.history_manager.add_entry(
            command='migration_status',
            details=f"Checked migration status for branch '{db_manager.config['current_branch']}'",
            status='success'
        )
    else:
        click.echo(f"Error: {result}")
        db_manager.history_manager.add_entry(
            command='migration_status',
            details=f"Failed to check migration status for branch '{db_manager.config['current_branch']}'",
            status='failed',
            error=result
        )


@cli.command()
@click.option("--source", prompt="Source branch name", help="The branch to merge from.")
@click.option("--target", prompt="Target branch name", help="The branch to merge into.")
def merge_branch(source, target):
    """Merge changes from source branch into target branch."""
    db_manager = DatabaseManager()
    success, message = db_manager.merge_branch(source, target)

    if success:
        db_manager.history_manager.add_entry(
            command='merge_branch',
            details=f"Merged branch '{source}' into '{target}'",
            status='success'
        )
        click.echo(message)
    else:
        db_manager.history_manager.add_entry(
            command='merge_branch',
            details=f"Failed to merge branch '{source}' into '{target}'",
            status='failed',
            error=message
        )
        click.echo(f"Merge failed: {message}")


@cli.command()
def studio():
    """Launch the MyDB Studio GUI interface."""
    try:
        import streamlit  # noqa: F401
        studio_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "studio.py")
        subprocess.run([sys.executable, "-m", "streamlit", "run", studio_path], check=False)
    except ImportError:
        click.echo("Streamlit is required to run the studio. Install it with: pip install streamlit")


@cli.command()
@click.option('--limit', type=int, help='Limit the number of entries to show')
def history(limit):
    """Show command history with details."""
    db_manager = DatabaseManager()
    history_entries = db_manager.history_manager.get_history(limit)

    if not history_entries:
        click.echo("No history entries found.")
        return

    headers = ['Timestamp', 'Status', 'Command', 'Details', 'Error/SQL Query']
    click.echo("\nCommand History:")
    click.echo(tabulate(history_entries, headers=headers, tablefmt='grid'))


@cli.command()
@click.option("--table", prompt="Table name", help="Name of the table to export")
@click.option("--file", help="Path to save the exported file (optional)")
@click.option("--format", type=click.Choice(['csv', 'pdf'], case_sensitive=False), default='csv',
              help="Export format (csv or pdf)")
def export_data(table, file, format):
    """Export data from a table to a CSV or PDF file."""
    db_manager = DatabaseManager()
    success, result = db_manager.export_data(table, file, format)

    if success:
        db_manager.history_manager.add_entry(
            command='export_data',
            details=f"Exported data from table '{table}' to {format.upper()} file '{result}'",
            status='success'
        )
        click.echo(f"Data exported successfully. File saved as: {result}")
    else:
        db_manager.history_manager.add_entry(
            command='export_data',
            details=f"Failed to export data from table '{table}' to {format.upper()} format",
            status='failed',
            error=result
        )
        click.echo(f"Export failed: {result}")


@cli.command()
@click.option("--table", prompt="Table name", help="Name of the table to import data into")
@click.option("--file", prompt="File path", type=click.Path(exists=True), help="Path of the CSV file to import")
@click.option("--create", is_flag=True, help="Create the table if it doesn't exist")
def import_data(table, file, create):
    """Import data from a CSV file into a table."""
    db_manager = DatabaseManager()
    success, message = db_manager.import_data(table, file, create_if_not_exists=create)

    if success:
        db_manager.history_manager.add_entry(
            command='import_data',
            details=f"Imported data into table '{table}' from file '{file}'" + (" (table created)" if create else ""),
            status='success'
        )
        click.echo(message)
    else:
        db_manager.history_manager.add_entry(
            command='import_data',
            details=f"Failed to import data into table '{table}' from file '{file}'",
            status='failed',
            error=message
        )
        click.echo(f"Import failed: {message}")


@cli.command()
@click.option('--before', help='Clear history before this date (YYYY-MM-DD)')
@click.confirmation_option(prompt='Are you sure you want to clear the history?')
def clear_history(before):
    """Clear command history."""
    db_manager = DatabaseManager()

    before_date = None
    if before:
        try:
            before_date = datetime.strptime(before, '%Y-%m-%d')
        except ValueError:
            click.echo("Invalid date format. Please use YYYY-MM-DD")
            return

    if db_manager.history_manager.clear_history(before_date):
        message = "History cleared successfully"
        if before_date:
            message += f" (entries before {before})"
        click.echo(message)
    else:
        click.echo("Failed to clear history")


@cli.command()
@click.option('--path', help='Custom backup file path')
def backup_history(path):
    """Backup command history to a file."""
    db_manager = DatabaseManager()

    if db_manager.history_manager.backup_history(path):
        click.echo("History backup created successfully")
    else:
        click.echo("Failed to create history backup")


@cli.command()
def see_databases():
    """List all configured databases."""
    db_manager = DatabaseManager()
    db_manager.see_databases()


@cli.command()
@click.option("--name", prompt="Database name", help="Name for this database connection")
@click.option("--host", prompt="Host", default="localhost", help="Database host")
@click.option("--port", prompt="Port", default=3306, type=int, help="Database port")
@click.option("--user", prompt="User", help="Database user")
@click.option("--password", prompt="Password", hide_input=True, help="Database password")
@click.option("--database", prompt="Database", help="Database name")
def connect_database(name, host, port, user, password, database):
    """Connect to a new MySQL database."""
    db_manager = DatabaseManager()
    db_manager.connect_database(name, host, user, password, database, port=port)


@cli.command()
def reach_home():
    """Connect back to the default mydb database."""
    db_manager = DatabaseManager()
    db_manager.reach_home()


if __name__ == '__main__':
    cli()
