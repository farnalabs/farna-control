"""Unit tests for farna.api.openapi.

The OpenAPI document must describe the body this API actually sends. FastAPI
auto-declares a ``422`` response shaped like its own ``HTTPValidationError``
(``detail`` as an array), while every error handler renders RFC 9457 Problem
Details with a string ``detail`` — the mismatch is exactly what the nightly
``Schemathesis API Fuzz`` gate fails on (``response_schema_conformance``). These
tests lock the corrected document and prove a real 422 body validates against
the schema the document advertises.
"""

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from farna.api.models.problem import ProblemDetail, ProblemType
from farna.api.openapi import (
    PROBLEM_DETAIL_NAME,
    PROBLEM_DETAIL_REF,
    PROBLEM_DETAIL_SCHEMA,
    VALIDATION_ERROR_REF,
    apply_error_response_schemas,
)


def _documented_responses(document: dict, status: str):
    for path_item in (document.get("paths") or {}).values():
        for operation in path_item.values():
            response = operation.get("responses", {}).get(status)
            if response is not None:
                yield response


def _live_document() -> dict:
    from farna.api.main import app

    return app.openapi()


def _validator_for(document: dict, ref: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": ref, "components": document["components"]})


def _one_path(responses: dict) -> dict:
    return {"/things": {"get": {"responses": responses}}}


class TestApplyErrorResponseSchemas:
    """Direct coverage of the document rewrite, independent of app import."""

    def test_swaps_validation_error_refs_for_problem_details(self) -> None:
        document = {
            "paths": _one_path(
                {
                    "422": {"content": {"application/json": {"schema": {"$ref": VALIDATION_ERROR_REF}}}},
                    "200": {"description": "ok"},
                }
            ),
            "components": {"schemas": {"HTTPValidationError": {"type": "object"}, "ValidationError": {"type": "object"}}},
        }

        apply_error_response_schemas(document)

        responses = document["paths"]["/things"]["get"]["responses"]
        schema = responses["422"]["content"]["application/json"]["schema"]
        assert schema == {"$ref": PROBLEM_DETAIL_REF}
        assert document["components"]["schemas"][PROBLEM_DETAIL_NAME]["type"] == "object"
        assert "HTTPValidationError" not in document["components"]["schemas"]
        assert responses["200"] == {"description": "ok"}

    def test_is_idempotent(self) -> None:
        document = {
            "paths": _one_path({"422": {"schema": {"$ref": VALIDATION_ERROR_REF}}}),
            "components": {"schemas": {"HTTPValidationError": {"type": "object"}}},
        }

        apply_error_response_schemas(document)
        first = repr(document)

        apply_error_response_schemas(document)

        assert repr(document) == first

    def test_document_without_validation_responses_needs_no_problem_detail(self) -> None:
        """``swaps == 0`` with no existing component is a true no-op.

        A document that declares no request-validation response has nothing to
        rewrite and nothing to advertise, so the ``ProblemDetail`` component is
        not synthesised.
        """
        document = {"paths": _one_path({"200": {"description": "ok"}})}

        apply_error_response_schemas(document)

        assert PROBLEM_DETAIL_NAME not in document["components"]["schemas"]
        assert document["paths"]["/things"]["get"]["responses"] == {"200": {"description": "ok"}}

    def test_keeps_components_that_are_still_referenced(self) -> None:
        document = {
            "paths": _one_path({"422": {"schema": {"$ref": VALIDATION_ERROR_REF}}}),
            "components": {
                "schemas": {
                    "HTTPValidationError": {"properties": {"detail": {"$ref": "#/components/schemas/ValidationError"}}},
                    "ValidationError": {"type": "object"},
                    "Unrelated": {"properties": {"nested": {"$ref": "#/components/schemas/ValidationError"}}},
                }
            },
        }

        apply_error_response_schemas(document)

        assert "HTTPValidationError" not in document["components"]["schemas"]
        assert "ValidationError" in document["components"]["schemas"]


class TestProblemDetailSchema:
    """The published ProblemDetail component matches the runtime model."""

    def test_schema_properties_and_required_fields_match_the_runtime_model(self) -> None:
        runtime_fields = ProblemDetail.model_fields
        schema = PROBLEM_DETAIL_SCHEMA

        assert set(schema["properties"]) == set(runtime_fields)
        required = {name for name, field in runtime_fields.items() if field.is_required()}
        assert set(schema["required"]) == required

    def test_remedy_is_a_declared_optional_string_extension_member(self) -> None:
        remedy = PROBLEM_DETAIL_SCHEMA["properties"]["remedy"]

        assert remedy["type"] == "string"
        assert remedy["description"]
        assert "remedy" not in PROBLEM_DETAIL_SCHEMA["required"]


class TestLiveDocument:
    """The document the app serves, and the body it serves alongside it."""

    def test_no_fastapi_validation_error_ref_survives(self) -> None:
        document = _live_document()
        assert VALIDATION_ERROR_REF not in str(document)
        assert PROBLEM_DETAIL_REF in str(document)

    def test_every_declared_422_body_is_problem_details(self) -> None:
        document = _live_document()
        bodies = [response["content"]["application/json"]["schema"] for response in _documented_responses(document, "422") if "content" in response]
        assert bodies, "no 422 response bodies declared — the rewrite did not run"
        assert all(schema == {"$ref": PROBLEM_DETAIL_REF} for schema in bodies)

    def test_real_validation_error_body_matches_the_declared_schema(self) -> None:
        from farna.api.main import app

        client = TestClient(app)
        response = client.get("/api/v1/schemas", params=[("_fresh", "null")])

        assert response.status_code == 422, response.text
        body = response.json()
        assert body["type"] == "urn:problem:modulo:validation_error"
        assert isinstance(body["detail"], str)

        _validator_for(app.openapi(), PROBLEM_DETAIL_REF).validate(body)

    def test_refusal_problem_with_remedy_matches_the_declared_schema(self) -> None:
        body = ProblemDetail.from_type(
            ProblemType.CONFLICT,
            detail="No active model backend is configured.",
            code="first_run.reference_stack.model_routing_missing",
            remedy="Open Model routing and activate a model backend, then run the wizard again.",
        ).model_dump(mode="json", exclude_none=True)
        errors = list(_validator_for(_live_document(), PROBLEM_DETAIL_REF).iter_errors(body))

        assert not errors, [error.message for error in errors]
