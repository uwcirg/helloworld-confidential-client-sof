"""Abstract base for post-fetch response filters."""
from abc import ABC, abstractmethod


class ResponseFilter(ABC):
    """Optionally transform/filter a launch FHIR response using secondary source data.

    Filters run after a successful launch FHIR response, before returning to the client.
    They are resource-type aware and silently no-op on resource types they don't handle.
    """

    @abstractmethod
    def applies_to(self, resource_type: str) -> bool:
        """Return True if this filter should run for the given FHIR resource type."""
        pass

    @abstractmethod
    def filter(self, response_json: dict, launch_fhir_url: str) -> dict:
        """Given a FHIR response (resource or Bundle), return filtered version.

        :param response_json: FHIR resource or Bundle from the launch FHIR server
        :param launch_fhir_url: the launch FHIR base URL, i.e. the SMART on FHIR
            `iss` received at /auth/launch and held in the session
        """
        pass
