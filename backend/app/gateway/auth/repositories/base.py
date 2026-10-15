"""User repository interface for abstracting database operations."""

from abc import ABC, abstractmethod

from app.gateway.auth.models import User


class UserNotFoundError(LookupError):
    """Raised when a user repository operation targets a non-existent row.

    Subclass of :class:`LookupError` so callers that already catch
    ``LookupError`` for "missing entity" can keep working unchanged,
    while specific call sites can pin to this class to distinguish
    "concurrent delete during update" from other lookups.
    """


class CredentialsChangedError(ValueError):
    """Credentials changed after the caller verified its user snapshot."""


class DuplicateAccountError(ValueError):
    """A user already owns the requested account identifier."""


class UserRepository(ABC):
    """Abstract interface for user data storage.

    Implement this interface to support different storage backends
    (SQLite)
    """

    @abstractmethod
    async def create_user(self, user: User) -> User:
        """Create a new user.

        Args:
            user: User object to create

        Returns:
            Created User with ID assigned

        Raises:
            DuplicateAccountError: If email already exists
        """
        raise NotImplementedError

    @abstractmethod
    async def create_first_admin(self, user: User) -> User:
        """Atomically claim initialization and create the first administrator."""
        raise NotImplementedError

    @abstractmethod
    async def replace_credentials(self, user: User, *, expected_password_hash: str | None) -> User:
        """Replace credentials and increment the persisted session version atomically."""
        raise NotImplementedError

    @abstractmethod
    async def rehash_password(self, user_id: str, expected_hash: str, new_hash: str) -> bool:
        """Upgrade an unchanged hash without overwriting concurrent credential changes."""
        raise NotImplementedError

    @abstractmethod
    async def get_user_by_id(self, user_id: str) -> User | None:
        """Get user by ID.

        Args:
            user_id: User UUID as string

        Returns:
            User if found, None otherwise
        """
        raise NotImplementedError

    @abstractmethod
    async def get_user_by_email(self, email: str) -> User | None:
        """Get user by email.

        Args:
            email: User email address

        Returns:
            User if found, None otherwise
        """
        raise NotImplementedError

    @abstractmethod
    async def update_user(self, user: User) -> User:
        """Update an existing user.

        Args:
            user: User object with updated fields

        Returns:
            Updated User

        Raises:
            UserNotFoundError: If no row exists for ``user.id``. This is
                a hard failure (not a no-op) so callers cannot mistake a
                concurrent-delete race for a successful update.
        """
        raise NotImplementedError

    @abstractmethod
    async def rotate_token_version(self, user_id: str, *, expected_password_hash: str | None = None) -> int:
        """Atomically increment and return the user's active token version.

        Concurrent successful logins must receive distinct versions so only
        the latest database value remains valid.

        Raises:
            UserNotFoundError: If the user no longer exists.
            CredentialsChangedError: If the verified password hash no longer matches.
        """
        raise NotImplementedError

    @abstractmethod
    async def count_users(self) -> int:
        """Return total number of registered users."""
        raise NotImplementedError

    @abstractmethod
    async def count_admin_users(self) -> int:
        """Return number of users with system_role == 'admin'."""
        raise NotImplementedError

    @abstractmethod
    async def get_user_by_oauth(self, provider: str, oauth_id: str) -> User | None:
        """Get user by OAuth provider and ID.

        Args:
            provider: OAuth provider name (e.g. 'github', 'google')
            oauth_id: User ID from the OAuth provider

        Returns:
            User if found, None otherwise
        """
        raise NotImplementedError
