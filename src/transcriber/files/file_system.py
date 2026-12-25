"""Abstract file system service for dependency injection."""

import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import override

from transcriber.config import TranscribeConfig
from transcriber.constants import DELETED_DIR_NAME

# Added to a file's name while it is being written
PARTIAL_SUFFIX = ".partial"


def write_text_atomically(path: Path, text: str) -> None:
    """Write a whole text file, or leave the one that was there as it is.

    A transcript can be the only copy of its text, once its audio is archived, so a full disk or
    a kill in the middle of a write must not cost it.
    """
    partial = path.with_name(path.name + PARTIAL_SUFFIX)
    try:
        with partial.open("w", encoding="utf-8") as file:
            _ = file.write(text)
            file.flush()
            # Otherwise a power cut could keep the replacement and lose its content.
            os.fsync(file.fileno())
        if path.exists():
            shutil.copymode(path, partial)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


class FileSystemService(ABC):
    """Abstract interface for file system operations."""

    config: TranscribeConfig

    def __init__(self, config: TranscribeConfig):
        """Initialize the file system service with configuration.

        Args:
            config: The transcribe configuration to use for file operations.

        """
        self.config = config

    @abstractmethod
    def file_exists(self, path: Path) -> bool:
        """Check if a file exists.

        Args:
            path: Path to the file.

        Returns:
            bool: True if the file exists, False otherwise.

        """
        ...

    @abstractmethod
    def directory_exists(self, path: Path) -> bool:
        """Check if a directory exists.

        Args:
            path: Path to the directory.

        Returns:
            bool: True if the directory exists, False otherwise.

        """
        ...

    @abstractmethod
    def ensure_directory_exists(self, directory: Path) -> None:
        """Create directory and any necessary parent directories if they don't exist."""
        ...

    @abstractmethod
    def read_file(self, path: Path) -> str:
        """Read file contents.

        Args:
            path: Path to the file to read.

        Returns:
            str: The file contents.

        Raises:
            FileNotFoundError: If the file does not exist.

        """
        ...

    @abstractmethod
    def write_file(self, path: Path, content: str) -> None:
        """Write file contents.

        Args:
            path: Path to the file to write.
            content: Content to write.

        """
        ...

    @abstractmethod
    def delete_file(self, path: Path) -> None:
        """Delete a file.

        Args:
            path: Path to the file to delete.

        Raises:
            FileNotFoundError: If the file does not exist.

        """
        ...

    @abstractmethod
    def delete_directory(self, path: Path) -> None:
        """Delete a file.

        Args:
            path: Path to the file to delete.

        Raises:
            FileNotFoundError: If the file does not exist.

        """
        ...

    @abstractmethod
    def move_file(self, source: Path, destination: Path) -> None:
        """Move or rename a file from source to destination.

        Args:
            source: Path to the existing file.
            destination: Path to the new location.

        Raises:
            FileNotFoundError: If the source file does not exist.

        """
        ...

    @abstractmethod
    def create_directory(self, path: Path) -> None:
        """Create a directory.

        Args:
            path: Path to the directory to create.

        """
        ...

    @abstractmethod
    def rename_directory(self, from_path: Path, to_path: Path) -> None:
        """Rename/move a directory.

        Args:
            from_path: Source directory path.
            to_path: Destination directory path.

        Raises:
            FileNotFoundError: If the source directory does not exist.

        """
        ...

    @abstractmethod
    def list_directory(self, path: Path) -> list[Path]:
        """List all items (files and directories) in a directory (non-recursive).

        Args:
            path: Path to the directory to list.

        Returns:
            list[Path]: List of paths in the directory.

        """
        ...

    @abstractmethod
    def get_mtime(self, path: Path) -> float:
        """Get the modification time of a file or directory.

        Args:
            path: Path to the file or directory.

        Returns:
            float: The modification time as a Unix timestamp.

        Raises:
            OSError: When failing to get time.

        """
        ...


class RealFileSystemService(FileSystemService):
    """Real file system operations."""

    def _get_backup_path(self, path: Path) -> Path:
        """Get the backup path for a file or directory.

        Args:
            path: Path to the file or directory to backup.

        Returns:
            Path: The backup path where the item should be moved.

        """
        # Always use store_dir as the root for backup structure
        root_dir = self.config.general.store_dir
        deleted_dir = root_dir / DELETED_DIR_NAME

        try:
            # Try to preserve relative structure from store_dir
            relative_path = path.relative_to(root_dir)
            backup_path = deleted_dir / relative_path
        except ValueError:
            # Paths outside the managed store use a flat backup structure.
            # Collision handling is centralized in _get_unique_backup_path().
            backup_path = deleted_dir / path.name

        return backup_path

    @override
    def file_exists(self, path: Path) -> bool:
        """Check if a file exists.

        Args:
            path: Path to the file to check.

        Returns:
            bool: True if the file exists, False otherwise.

        """
        return path.is_file()

    @override
    def directory_exists(self, path: Path) -> bool:
        """Check if a directory exists.

        Args:
            path: Path to the directory to check.

        Returns:
            bool: True if the directory exists, False otherwise.

        """
        return path.is_dir()

    @override
    def ensure_directory_exists(self, directory: Path) -> None:
        """Create directory and any necessary parent directories if they don't exist."""
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)

    @override
    def read_file(self, path: Path) -> str:
        """Read file contents.

        Args:
            path: Path to the file to read.

        Returns:
            str: The file contents as a UTF-8 string, without the byte order mark some Windows editors add.

        """
        return path.read_text(encoding="utf-8-sig")

    @override
    def write_file(self, path: Path, content: str) -> None:
        """Write file contents.

        Args:
            path: Path to the file to write.
            content: Content to write to the file.

        """
        write_text_atomically(path, content)

    @override
    def delete_file(self, path: Path) -> None:
        """Delete a file.

        Args:
            path: Path to the file to delete.

        Raises:
            FileNotFoundError: If the file does not exist.

        """
        if not path.exists():
            msg = f"File not found: {path}"
            raise FileNotFoundError(msg)

        if self.config.general.safe_delete:
            backup_path = self._get_unique_backup_path(path)

            # Ensure the backup directory exists
            backup_path.parent.mkdir(parents=True, exist_ok=True)

            # shutil.move falls back to copy-and-delete when the backup resides
            # on a different filesystem, unlike Path.rename.
            shutil.move(str(path), str(backup_path))
        else:
            path.unlink()

    def _get_unique_backup_path(self, path: Path) -> Path:
        """Return a backup path that does not already exist."""
        backup_path = self._get_backup_path(path)

        if not backup_path.exists():
            return backup_path

        counter = 1
        while True:
            candidate = backup_path.with_name(f"{backup_path.name}.{counter}")
            if not candidate.exists():
                return candidate
            counter += 1

    @override
    def delete_directory(self, path: Path) -> None:
        """Delete a directory.

        Args:
            path: Path to the directory to delete.

        Raises:
            FileNotFoundError: If the directory does not exist.

        """
        if self.config.general.safe_delete:
            backup_path = self._get_unique_backup_path(path)

            # Ensure the backup directory exists
            backup_path.parent.mkdir(parents=True, exist_ok=True)

            # Move directory to backup location
            shutil.move(str(path), str(backup_path))
        else:
            shutil.rmtree(path)

    @override
    def move_file(self, source: Path, destination: Path) -> None:
        """Move or rename a file from source to destination.

        Args:
            source: Path to the existing file.
            destination: Path to the new location.

        """
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))

    @override
    def create_directory(self, path: Path) -> None:
        """Create a directory.

        Args:
            path: Path to the directory to create.

        """
        path.mkdir(parents=True, exist_ok=True)

    @override
    def rename_directory(self, from_path: Path, to_path: Path) -> None:
        """Rename/move a directory.

        Args:
            from_path: Source directory path.
            to_path: Destination directory path.

        """
        shutil.move(str(from_path), str(to_path))

    @override
    def list_directory(self, path: Path) -> list[Path]:
        """List all items (files and directories) in a directory.

        Args:
            path: Path to the directory to list.

        Returns:
            list[Path]: List of paths in the directory.

        """
        return list(path.glob("*"))

    @override
    def get_mtime(self, path: Path) -> float:
        """Get the modification time of a file or directory.

        Args:
            path: Path to the file or directory.

        Returns:
            float: The modification time as a Unix timestamp.

        Raises:
            OSError: When failing to get time.

        """
        return path.stat().st_mtime
