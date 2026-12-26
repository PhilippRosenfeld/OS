import sqlite3
from datetime import datetime
from pathlib import Path

from horus.filesystem.cipher import decrypt_bytes, encrypt_bytes
from horus.filesystem.node import DirectoryNotEmptyError, Node, NodeType
from horus.filesystem.path_utils import resolve_path as _resolve_path
from horus.filesystem.permissions import octal_to_permissions, require_metadata_change, require_read, require_write, require_write_encrypted
from horus.filesystem.vfs import VFS
from horus.session.user import UserRole


class SQLiteVFS(VFS):
    """SQLite-backed filesystem. Persists across app restarts: the schema is
    created on first use, and existing data is left alone on later opens --
    callers should check is_empty() before deciding whether to run the
    initial seed (see filesystem.seed), so a returning save isn't wiped."""

    def __init__(self, db_path: str | Path) -> None:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def is_empty(self) -> bool:
        """True if nothing besides the root directory has been created yet."""
        row = self._conn.execute("SELECT COUNT(*) AS n FROM nodes WHERE path != '/'").fetchone()
        return row["n"] == 0

    def _init_schema(self) -> None:
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS nodes (
                path TEXT PRIMARY KEY,
                parent_path TEXT,
                name TEXT NOT NULL,
                type TEXT NOT NULL CHECK(type IN ('file', 'directory')),
                owner TEXT NOT NULL DEFAULT 'root',
                permissions TEXT NOT NULL DEFAULT 'rwxr-xr-x',
                created_at TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                protected INTEGER NOT NULL DEFAULT 0,
                immutable INTEGER NOT NULL DEFAULT 0,
                size INTEGER NOT NULL DEFAULT 0,
                content TEXT
            )
        """)
        # migration: a save created before 'protected' existed won't have the column yet
        existing_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(nodes)")}
        if "protected" not in existing_columns:
            self._conn.execute("ALTER TABLE nodes ADD COLUMN protected INTEGER NOT NULL DEFAULT 0")
        if "immutable" not in existing_columns:
            self._conn.execute("ALTER TABLE nodes ADD COLUMN immutable INTEGER NOT NULL DEFAULT 0")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_parent_path ON nodes(parent_path)")
        now = self._now()
        self._conn.execute(
            "INSERT OR IGNORE INTO nodes (path, parent_path, name, type, owner, permissions, created_at, modified_at, hidden, size) "
            "VALUES ('/', NULL, '/', 'directory', 'root', 'rwxr-xr-x', ?, ?, 0, 0)",
            (now, now),
        )
        self._conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> Node:
        return Node(
            name=row["name"],
            type=NodeType(row["type"]),
            owner=row["owner"],
            permissions=row["permissions"],
            created_at=datetime.fromisoformat(row["created_at"]),
            modified_at=datetime.fromisoformat(row["modified_at"]),
            hidden=bool(row["hidden"]),
            protected=bool(row["protected"]),
            immutable=bool(row["immutable"]),
            size=row["size"],
        )

    def _node_with_dir_size(self, row: sqlite3.Row) -> Node:
        """Like _row_to_node, but a directory's size is the sum of every file
        inside it, recursively, hidden ones included -- derived on every read
        rather than stored, so it can never go stale (the stored size of a
        directory row always stays 0)."""
        node = self._row_to_node(row)
        if node.type == NodeType.DIRECTORY:
            prefix = row["path"].rstrip("/") + "/"
            # substr() instead of LIKE, so '%'/'_' in names aren't treated as wildcards
            node.size = self._conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM nodes WHERE type = ? AND substr(path, 1, ?) = ?",
                (NodeType.FILE.value, len(prefix), prefix),
            ).fetchone()[0]
        return node

    def _fetch(self, path: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM nodes WHERE path = ?", (path,)).fetchone()

    def _parent_path(self, path: str) -> str:
        """Internal: the path of the parent directory for a non-root path."""
        segments = [seg for seg in path.split("/") if seg]
        if not segments:
            raise ValueError("Cannot resolve parent of root")
        return "/" + "/".join(segments[:-1])

    def _fetch_parent_dir(self, parent_path: str) -> sqlite3.Row:
        """Internal: the row of the directory something is to be created in."""
        row = self._fetch(parent_path)
        if row is None:
            raise FileNotFoundError(f"no such directory: {parent_path}")
        if row["type"] != NodeType.DIRECTORY.value:
            raise NotADirectoryError(parent_path)
        return row

    # --- path handling ---

    def resolve_path(self, path: str, cwd: str) -> str:
        return _resolve_path(path, cwd)

    # --- public methods ---

    def exists(self, path: str) -> bool:
        return self._fetch(path) is not None

    def list_dir(self, path: str, show_all: bool = False, recursive: bool = False) -> list[Node]:
        """Returns the content of a given directory as a list.
        show_all: include hidden entries (Node.hidden).
        recursive: also descend into subdirectories, flattening their entries into the same list."""
        row = self._fetch(path)
        if row is None:
            raise FileNotFoundError(path)
        if row["type"] != NodeType.DIRECTORY.value:
            raise NotADirectoryError(path)

        query = "SELECT * FROM nodes WHERE parent_path = ?"
        if not show_all:
            query += " AND hidden = 0"
        query += " ORDER BY name"
        children = self._conn.execute(query, (path,)).fetchall()

        entries: list[Node] = []
        for child in children:
            entries.append(self._node_with_dir_size(child))
            if recursive and child["type"] == NodeType.DIRECTORY.value:
                child_path = path.rstrip("/") + "/" + child["name"]
                entries.extend(self.list_dir(child_path, show_all=show_all, recursive=True))
        return entries

    def read_file(self, path: str, user: str) -> str:
        """Reads the content of a file and returns it as a string."""
        row = self._fetch(path)
        if row is None or row["type"] != NodeType.FILE.value:
            raise FileNotFoundError(path)
        require_read(self._row_to_node(row), user, path)
        return row["content"] or ""

    def write_file(self, path: str, content: str, user: str, protected: bool = False, immutable: bool = False) -> None:
        """Writes text to a file, creating it if it doesn't already exist.

        protected only takes effect when creating a new file -- rewriting an
        existing file's content never changes its protected status."""
        parent_path = self._parent_path(path)
        parent_row = self._fetch_parent_dir(parent_path)

        parent_node = self._row_to_node(parent_row)
        name = path.rsplit("/", 1)[-1]
        now = self._now()
        existing = self._fetch(path)

        if existing is not None:
            existing_node = self._row_to_node(existing)
            require_write(existing_node, user, path)

            self._conn.execute(
                "UPDATE nodes SET content = ?, size = ?, modified_at = ? WHERE path = ?",
                (content, len(content), now, path),
            )
        else:
            require_write(parent_node, user, path)

            self._conn.execute(
                "INSERT INTO nodes (path, parent_path, name, type, owner, permissions, "
                "created_at, modified_at, hidden, protected, immutable, size, content) "
                "VALUES (?, ?, ?, 'file', ?, 'rwxr-xr-x', ?, ?, 0, ?, ?, ?, ?)",
                (path, parent_path, name, user, now, now, int(protected), int(immutable), len(content), content),
            )
        self._conn.commit()


    def mkdir(self, path: str, user: str, hidden: bool = False, protected: bool = False, immutable: bool = False) -> None:
        """Creates a directory at the given path."""
        parent_path = self._parent_path(path)
        parent_row = self._fetch_parent_dir(parent_path)
        if self.exists(path):
            raise FileExistsError(path)

        parent_node = self._row_to_node(parent_row)
        require_write(parent_node, user, path)

        name = path.rsplit("/", 1)[-1]
        now = self._now()
        self._conn.execute(
            "INSERT INTO nodes (path, parent_path, name, type, owner, permissions, created_at, modified_at, hidden, protected, immutable, size) "
            "VALUES (?, ?, ?, 'directory', ?, 'rwxr-xr-x', ?, ?, ?, ?, ?, 0)",
            (path, parent_path, name, user, now, now, int(hidden), int(protected), int(immutable)),
        )
        self._conn.commit()

    def get_meta(self, path: str) -> Node:
        row = self._fetch(path)
        if row is None:
            raise FileNotFoundError(path)
        return self._node_with_dir_size(row)

    def get_file_type(self, path: str) -> str:
        node = self.get_meta(path)
        if node.type == NodeType.DIRECTORY:
            return ".dir"
        return Path(node.name).suffix

    def remove(self, path: str, user: str) -> None:
        """Removes a file or directory at the given path. If it's a directory,
        it must be empty."""
        row = self._fetch(path)
        if row is None:
            raise FileNotFoundError(path)

        node = self._row_to_node(row)
        require_write(node, user, path)

        if row["type"] == NodeType.DIRECTORY.value:
            children = self._conn.execute(
                "SELECT COUNT(*) AS n FROM nodes WHERE parent_path = ?", (path,)
            ).fetchone()
            if children["n"] > 0:
                raise DirectoryNotEmptyError(path)

        self._conn.execute("DELETE FROM nodes WHERE path = ?", (path,))
        self._conn.commit()

    def chmod(self, path: str, mode: str, user: str) -> None:
        row = self._fetch(path)
        if row is None:
            raise FileNotFoundError(path)
        node = self._row_to_node(row)
        require_metadata_change(node, user, path)

        new_permissions = octal_to_permissions(mode)
        self._conn.execute(
            "UPDATE nodes SET permissions = ?, modified_at = ? WHERE path = ?",
            (new_permissions, self._now(), path),
        )
        self._conn.commit()

    def set_owner(self, path: str, owner: str) -> None:
        if self._fetch(path) is None:
            raise FileNotFoundError(path)
        self._conn.execute("UPDATE nodes SET owner = ? WHERE path = ?", (owner, path))
        self._conn.commit()

    def set_attributes(self, path: str, user: str, protected: bool = None,
                        hidden: bool = None, immutable: bool = None) -> None:
        row = self._fetch(path)
        if row is None:
            raise FileNotFoundError(path)
        node = self._row_to_node(row)
        require_metadata_change(node, user, path)

        updates, params = [], []
        if protected is not None:
            updates.append("protected = ?")
            params.append(int(protected))
        if hidden is not None:
            updates.append("hidden = ?")
            params.append(int(hidden))
        if immutable is not None:
            updates.append("immutable = ?")
            params.append(int(immutable))
        if not updates:
            return

        updates.append("modified_at = ?")
        params.append(self._now())
        params.append(path)
        self._conn.execute(f"UPDATE nodes SET {', '.join(updates)} WHERE path = ?", params)
        self._conn.commit()

    def encrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        row = self._fetch(path)
        if row is None or row["type"] != NodeType.FILE.value:
            raise FileNotFoundError(path)
        if row["name"].endswith(".crypt"):
            raise ValueError(f"'{path}' is already encrypted")
        require_write_encrypted(self._row_to_node(row), user, role, path)

        new_path = path + ".crypt"
        if self.exists(new_path):
            raise FileExistsError(new_path)

        stored = encrypt_bytes((row["content"] or "").encode("utf-8"), key, method)
        self._conn.execute(
            "UPDATE nodes SET path = ?, name = ?, content = ?, size = ?, modified_at = ? WHERE path = ?",
            (new_path, row["name"] + ".crypt", stored, len(stored), self._now(), path),
        )
        self._conn.commit()
        return new_path

    def decrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        row = self._fetch(path)
        if row is None or row["type"] != NodeType.FILE.value:
            raise FileNotFoundError(path)
        if not row["name"].endswith(".crypt"):
            raise ValueError(f"'{path}' is not encrypted")
        require_write_encrypted(self._row_to_node(row), user, role, path)

        plaintext = decrypt_bytes(row["content"] or "", key, method)

        new_path = path[:-len(".crypt")]
        if self.exists(new_path):
            raise FileExistsError(new_path)

        content = plaintext.decode("utf-8")
        self._conn.execute(
            "UPDATE nodes SET path = ?, name = ?, content = ?, size = ?, modified_at = ? WHERE path = ?",
            (new_path, row["name"][:-len(".crypt")], content, len(content), self._now(), path),
        )
        self._conn.commit()
        return new_path
    
    def touch(self, path: str, user: str) -> None:
        """Creates an empty file at `path` (or updates its mtime if it exists).
        If the file is protected or immutable, the user must have the
        appropriate role"""
        row = self._fetch(path)
        now = self._now()
        if row is None:
            self.write_file(path, "", user)
            return
        node = self._row_to_node(row)
        require_write(node, user, path)
        self._conn.execute(
            "UPDATE nodes SET modified_at = ? WHERE path = ?",
            (now, path),
        )
        self._conn.commit()
        
    def move(self, source: str, destination: str, user: str) -> None:
        row = self._fetch(source)
        if row is None:
            raise FileNotFoundError(source)
        if destination == source or destination.startswith(source.rstrip("/") + "/"):
            raise ValueError(f"cannot move '{source}' into itself")
        require_write(self._row_to_node(row), user, source)
        
        parent_path = self._parent_path(destination)
        parent_row = self ._fetch_parent_dir(parent_path)
        existing = self._fetch(destination)
        if existing is not None and "directory" in (existing["type"], row["type"]):
            raise FileExistsError(destination)
        require_write(self._row_to_node(existing if existing is not None else parent_row), user, destination)
        
        name = destination.rsplit("/", 1)[-1]
        below = source + "/"
        rest = len(source) + 1 #sql substring counts from 1
        with self._conn:
            self._conn.execute("DELETE FROM nodes WHERE path = ?", (destination,))
            self._conn.execute(
                "UPDATE nodes SET path = ?, parent_path = ?, name = ? WHERE path = ?",
                (destination, parent_path, name, source),
            )
            self._conn.execute(  # everything inside a moved directory
                "UPDATE nodes SET path = ? || substr(path, ?), parent_path = ? || substr(parent_path, ?) "
                "WHERE substr(path, 1, ?) = ?",
                (destination, rest, destination, rest, len(below), below),
        )
        
        
        
