from abc import ABC, abstractmethod

from horus.filesystem.node import Node
from horus.session.user import UserRole


class VFS(ABC):
    """Abstract interface for the virtual filesystem. Commands and the
    Kernel only ever depend on this — never on a concrete backend."""

    @abstractmethod
    def resolve_path(self, path: str, cwd: str) -> str:
        """Resolve a possibly-relative path against cwd into an absolute,
        normalized path (handles '.', '..', '~', leading '/')."""
        pass

    @abstractmethod
    def list_dir(self, path: str, show_all: bool, recursive: bool) -> list[Node]:
        pass

    @abstractmethod
    def mkdir(self, path: str, user: str, hidden: bool = False, protected: bool = False) -> None:
        pass

    @abstractmethod
    def exists(self, path: str) -> bool:
        pass

    @abstractmethod
    def write_file(self, path: str, content: str, user: str, protected: bool = False) -> None:
        pass

    @abstractmethod
    def read_file(self, path: str, user: str) -> str:
        pass
    
    @abstractmethod
    def remove(self, path: str,  user: str) -> None:
        pass

    @abstractmethod
    def chmod(self, path: str, user: str, mode: str) -> None:
        """Mode is a 3-digit octal string, e.g. '755'."""
        pass

    @abstractmethod
    def set_owner(self, path: str, owner: str) -> None:
        """Hands `path` to `owner`, without any permission check -- for setting
        up a filesystem, no command offers this."""
        pass

    @abstractmethod
    def set_attributes(self, path: str, user: str, protected: bool = None,
                        hidden: bool = None, immutable: bool = None) -> None:
        """Updates only the attributes explicitly passed (non-None)."""
        pass
    
    @abstractmethod
    def get_file_type(self, path: str) -> str:
        """Returns the file's extension with the leading dot (e.g. '.txt'
        for 'notes.txt', '' for a file with no extension), or '.dir' for
        directories."""
        pass

    @abstractmethod
    def encrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        """Encrypts a file's content in place and renames it by appending
        '.crypt' (see filesystem/file_types.py), so it's no longer treated
        as its original type (e.g. cat refuses it). Returns the new path.

        Permission check is stricter/different from every other write path
        (see permissions.can_write_encrypted): a protected file only needs
        `role` to be ADMIN or higher (not literally the 'root' account), and
        an immutable file can be acted on directly by ROOT (no chattr-first
        step needed)."""
        pass

    @abstractmethod
    def decrypt_file(self, path: str, user: str, role: UserRole, key: str, method: str = "xor") -> str:
        """Reverses encrypt_file(): strips '.crypt' from the name and
        restores the original content. `method` must be the exact one the
        file was encrypted with -- it is not auto-detected, so the wrong
        method fails exactly like the wrong key (cipher.WrongKeyError).
        Returns the new (original) path. See encrypt_file() for `role`."""
        pass
    
    @abstractmethod
    def touch(self, path: str, user: str) -> None:
        """Creates an empty file at `path` (or updates its mtime if it exists).
        If the file is protected or immutable, the user must have the
        appropriate role"""
        pass

    @abstractmethod
    def move(self, source: str, destination: str, user: str) -> None:
        """Moves or renames `source` to the path `destination`, keeping owner,
        permissions and attributes. Replaces a file, never a directory."""
        pass