"""Read-only plugin service contract for Context State Engine."""

from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("context-state")
class ContextStateService(Protocol):
    """Read JSON-compatible state snapshots for one platform user."""

    async def get_context(
        self,
        platform_id: str,
        platform_user_id: str,
        domains: list[str] | None = None,
    ) -> dict[str, object]:
        """Return a read-only ContextSnapshot DTO.

        Args:
            platform_id: AstrBot platform adapter instance ID.
            platform_user_id: Platform user ID in that adapter namespace.
            domains: Optional domains to include; defaults to all supported.

        Returns:
            A JSON-compatible snapshot containing ``schema_version`` and
            per-domain projections.

        Raises:
            ValueError: If an identity argument or domain is invalid.
            TimeoutError: If the state query exceeds its deadline.
        """
        ...
