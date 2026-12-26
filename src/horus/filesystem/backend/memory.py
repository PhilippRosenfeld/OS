from datetime import datetime
from pathlib import Path

from horus.filesystem.cipher import decrypt_bytes, encrypt_bytes
from horus.filesystem.node import DirectoryNotEmptyError, Node, NodeType
from horus.filesystem.path_utils import resolve_path as _resolve_path
from horus.filesystem.permissions import octal_to_permissions, require_metadata_change, require_read, require_write, require_write_encrypted
from horus.filesystem.vfs import VFS
from horus.session.user import UserRole


class _TreeNode:

    def __init__(self, meta: Node, content: str= "", children: dict[str, "_TreeNode"] = None) -> None:
        self.meta = meta
        self.content = content
        self.children = children if children is not None else {}

class InMemoryVFS(VFS):
    def __init__(self) -> None:
        self._root= _TreeNode(Node(name="/", type=NodeType.DIRECTORY))

    # --- path handling -------------------------------------------------------

    def resolve_path(self, path: str, cwd: str) -> str:
        return _resolve_path(path, cwd)

    def _walk(self, path:str) -> _TreeNode | None:
        """Internal: traverse the tree from root along the segments of
        an already-resolved absolute path. Returns None if any segment
        is missing."""
        segments = [seg for seg in path.split("/") if seg]
        node = self._root
        for seg in segments:
            if node.meta.type != NodeType.DIRECTORY:
                return None
            node = node.children.get(seg)
            if node is None:
                return None
        return node

    def _parent_and_name(self, path: str) -> tuple[_TreeNode, str]:
        """Internal: resolve the parent directory node and final segment
        name for a path, raising if the parent doesn't exist."""
        segments = [seg for seg in path.split("/") if seg]
        if not segments:
            raise ValueError("Cannot resolve parent of root")
        parent_path = "/" + "/".join(segments[:-1])
        name = segments[-1]
        parent = self._walk(parent_path)
        if parent is None:
            raise FileNotFoundError(f"no such directory: {parent_path}")
        if parent.meta.type != NodeType.DIRECTORY:
            raise NotADirectoryError(parent_path)

        return parent, name

    # --- public methods -------------------------------------------
    def exists(self, path: str) -> bool:
        """Checks if a given path exists"""
        return self._walk(path) is not None

    def list_dir(self, path: str, show_all: bool = False, recursive: bool = False) -> list[Node]:
        """Returns the content of a given directory as a list.
        show_all: include hidden entries (Node.hidden).
        recursive: also descend into subdirectories, flattening their entries into the same list."""
        cur_node = self._walk(path)

        if cur_node is None:
            raise FileNotFoundError(path)
        
        if cur_node.meta.type != NodeType.DIRECTORY:
            raise NotADirectoryError(path)

        self._update_dir_sizes(cur_node)
        return self._list(cur_node, show_all, recursive)

    def _list(self, dir_node: _TreeNode, show_all: bool, recursive: bool) -> list[Node]:
        """Internal: list_dir()'s walk, once directory sizes are up to date."""
        entries: list[Node] = []
        for child in dir_node.children.values():
            if not show_all and child.meta.hidden:
                continue
            entries.append(child.meta)
            if recursive and child.meta.type == NodeType.DIRECTORY:
                entries.extend(self._list(child, show_all, recursive=True))
        return entries

    def _update_dir_sizes(self, node: _TreeNode) -> int:
        """Internal: sets every directory's size (from `node` down) to the
        sum of everything inside it, recursively, hidden entries included --
        derived on every read rather than kept in sync on every write, so
        it can never go stale. Returns `node`'s own size."""
        if node.meta.type != NodeType.DIRECTORY:
            return node.meta.size
        node.meta.size = sum(self._update_dir_sizes(child) for child in node.children.values())
        return node.meta.size

    def read_file(self, path: str, user: str) -> str:
        """Reads the content of a file and returns it as a string.
        #TODO: Implement handlers for different file types"""
        file = self._walk(path)

        if file is None or file.meta.type != NodeType.FILE:
            raise FileNotFoundError(path)

        require_read(file.meta, user, path)

        return file.content

    def write_file(self, path: str, content: str, user: str, protected: bool = False) -> None:
        """Writes text to a file, creating it if it doesn't already exist.

        protected only takes effect when creating a new file -- rewriting an
        existing file's content never changes its protected status."""
        parent, name = self._parent_and_name(path)
        existing = parent.children.get(name)

        if existing is None:
            require_write(parent.meta, user, path)
            meta = Node(name=name, type=NodeType.FILE, size=len(content), owner=user, protected=protected)
            parent.children[name] = _TreeNode(meta, content=content)
        else:
            require_write(existing.meta, user, path)
            existing.content = content
            existing.meta.size = len(content)

    def mkdir(self, path: str, user: str, hidden: bool = False, protected: bool = False, immutable: bool = False) -> None:
        """Creates a directory at the given path."""
        parent, name = self._parent_and_name(path)
        if name in parent.children:
            raise FileExistsError(path)

        require_write(parent.meta, user, path)

        meta = Node(name=name, type=NodeType.DIRECTORY, owner=user, hidden=hidden, protected=protected, immutable=immutable)
        parent.children[name] = _TreeNode(meta)

    def get_meta(self, path: str) -> None:
        node = self._walk(path)
        if node is None:
            raise FileNotFoundError(path)
        self._update_dir_sizes(node)
        return node.meta

    def get_file_type(self, path: str) -> str:
        node = self.get_meta(path)
        if node.type == NodeType.DIRECTORY:
            return ".dir"
        return Path(node.name).suffix

    def remove(self, path: str, user: str) -> None:
        """Removes a file or directory at the given path. If it's a directory,
        it must be empty."""
        node = self._walk(path)
        if node is None:
            raise FileNotFoundError(path)

        require_write(node.meta, user, path)

        if node.meta.type == NodeType.DIRECTORY and node.children:
            raise DirectoryNotEmptyError(path)

        parent, name = self._parent_and_name(path)
        del parent.children[name]

    def chmod(self, path: str, mode: str, user: str) -> None:
        node = self._walk(path)
        if node is None:
            raise FileNotFoundError(path)
        require_metadata_change(node.meta, user, path)
        node.meta.permissions = octal_to_permissions(mode)

    def set_owner(self, path: str, owner: str) -> None:
        node = self._walk(path)
        if node is None:
            raise FileNotFoundError(path)
        node.meta.owner = owner

    def set_attributes(self, path: str, user: str, protected: bool = None,
                        hidden: bool = None, immutable: bool = None) -> None:
        node = self._walk(path)
        if node is None:
            raise FileNotFoundError(path)
        require_metadata_change(node.meta, user, path)
        if protected is not None:
            node.meta.protected = protected
        if hidden is not None:
            node.meta.hidden = hidden
        if immutable is not None:
            node.meta.immutable = immutable

    def encrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        node = self._walk(path)
        if node is None or node.meta.type != NodeType.FILE:
            raise FileNotFoundError(path)
        if node.meta.name.endswith(".crypt"):
            raise ValueError(f"'{path}' is already encrypted")
        require_write_encrypted(node.meta, user, role, path)

        parent, name = self._parent_and_name(path)
        new_name = name + ".crypt"
        if new_name in parent.children:
            raise FileExistsError(path + ".crypt")

        stored = encrypt_bytes(node.content.encode("utf-8"), key, method)
        del parent.children[name]
        node.meta.name = new_name
        node.meta.size = len(stored)
        node.content = stored
        parent.children[new_name] = node
        return path + ".crypt"

    def decrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        node = self._walk(path)
        if node is None or node.meta.type != NodeType.FILE:
            raise FileNotFoundError(path)
        if not node.meta.name.endswith(".crypt"):
            raise ValueError(f"'{path}' is not encrypted")
        require_write_encrypted(node.meta, user, role, path)

        plaintext = decrypt_bytes(node.content, key, method)

        parent, name = self._parent_and_name(path)
        new_name = name[:-len(".crypt")]
        new_path = path[:-len(".crypt")]
        if new_name in parent.children:
            raise FileExistsError(new_path)

        content = plaintext.decode("utf-8")
        del parent.children[name]
        node.meta.name = new_name
        node.meta.size = len(content)
        node.content = content
        parent.children[new_name] = node
        return new_path

    def touch(self, path: str, user: str) -> None:
        node = self._walk(path)
        if node is None:
            self.write_file(path, "", user)
            return
        require_write(node.meta, user, path)
        node.meta.modified_at = datetime.now()
        
    def move(self, source: str, destination: str, user: str) -> None:
        node = self._walk(source)
        if node is None:
            raise FileNotFoundError(source)
        if destination == source or destination.startswith(source.rstrip("/") + "/"):
            raise ValueError(f"cannot move '{source}' into itself")
        require_write(node.meta, user, source)
        
        parent, name = self._parent_and_name(destination)
        existing = parent.children.get(name)
        if existing is not None and NodeType.DIRECTORY in (existing.meta.type, node.meta.type):
            raise FileExistsError(destination)
        require_write(existing.meta if existing is not None else parent.meta, user, destination)
        
        old_parent, old_name = self._parent_and_name(source)
        del old_parent.children[old_name]
        node.meta.name = name
        parent.children[name] = node