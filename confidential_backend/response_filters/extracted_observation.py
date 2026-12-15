"""Filter launch FHIR Observations that already exist in the app FHIR server.

Some portion of the Observations in the launch FHIR server may have come from
app FHIR QuestionnaireResponses via $extract.  In such a case, the matching
Observations are tagged with an identifier during the extract and post process.

This filter removes any Observations from the launch FHIR response, where an
app FHIR Observation whose identifier matches the system/value pair used to
record the upstream (launch) FHIR server's Observation ID is found.

This mirrors the identifier convention established in fishmouth, where
update_identifier() stamps each app-side Observation with:
  system = <Epic FHIR base URL>
  value  = <Epic Observation.id>
"""
import requests
from flask import current_app

from confidential_backend.response_filters.response_filter import ResponseFilter


class ExtractedObservationFilter(ResponseFilter):

    def __init__(self, app_fhir_url: str):
        """
        :param app_fhir_url: base URL of the app FHIR server to query for existing observations
        """
        self._app_fhir_url = app_fhir_url

    def applies_to(self, resource_type: str) -> bool:
        return resource_type == "Observation"

    def filter(self, response_json: dict, launch_fhir_url: str) -> dict:
        """Remove Observations from response that are already present in app FHIR server.

        :param launch_fhir_url: SMART on FHIR `iss` from launch; the identifier system
            used to stamp upstream (launch) Observation IDs on app observations
        """
        if not launch_fhir_url:
            current_app.logger.warning(
                "ExtractedObservationFilter: no launch FHIR URL (iss); skipping filter")
            return response_json

        if response_json.get("resourceType") == "Bundle":
            return self._filter_bundle(response_json, launch_fhir_url)

        # single resource
        if response_json.get("resourceType") == "Observation":
            obs_id = response_json.get("id")
            if obs_id and self._already_extracted(obs_id, launch_fhir_url):
                # return an empty bundle rather than a bare null
                return {"resourceType": "Bundle", "total": 0, "entry": []}
            return response_json

        return response_json

    def _filter_bundle(self, bundle: dict, identifier_system: str) -> dict:
        entries = bundle.get("entry", [])
        if not entries:
            return bundle

        # collect all launch Observation IDs in one pass, then batch-query app FHIR
        obs_ids = [
            e["resource"]["id"]
            for e in entries
            if e.get("resource", {}).get("resourceType") == "Observation"
            and e.get("resource", {}).get("id")
        ]

        extracted_ids = self._fetch_extracted_ids(obs_ids, identifier_system)

        filtered_entries = [
            e for e in entries
            if not (
                e.get("resource", {}).get("resourceType") == "Observation"
                and e.get("resource", {}).get("id") in extracted_ids
            )
        ]

        result = dict(bundle)
        result["entry"] = filtered_entries
        result["total"] = len(filtered_entries)
        return result

    def _already_extracted(self, obs_id: str, identifier_system: str) -> bool:
        already_extracted = obs_id in self._fetch_extracted_ids([obs_id], identifier_system)
        if already_extracted:
            current_app.logger.debug(f"UPSTREAM Observation.id {obs_id} already extracted; filter out")
        return already_extracted

    def _fetch_extracted_ids(self, obs_ids: list, identifier_system: str) -> set:
        """Query app FHIR for Observations whose identifier.value matches any of obs_ids.

        Uses the identifier search parameter with the launch FHIR URL (`iss`) as system, e.g.:
          GET /Observation?identifier=https://epic.../fhir|obs-id-1,obs-id-2,...
        """
        if not obs_ids:
            return set()

        # FHIR allows comma-separated OR on identifier values; batch the lookup
        identifier_param = ",".join(
            f"{identifier_system}|{oid}" for oid in obs_ids
        )
        try:
            resp = requests.get(
                f"{self._app_fhir_url}/Observation",
                params={"identifier": identifier_param},
                timeout=10,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            current_app.logger.warning(
                f"ExtractedObservationFilter: app FHIR query failed, skipping filter: {e}"
            )
            return set()

        bundle = resp.json()
        extracted = set()
        for entry in bundle.get("entry", []):
            resource = entry.get("resource", {})
            for ident in resource.get("identifier", []):
                if ident.get("system") == identifier_system:
                    extracted.add(ident["value"])  # value = launch server Observation.id
        return extracted
