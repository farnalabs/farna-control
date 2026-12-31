# SCIM 2.0 conformance matrix

Readable companion view of [conformance-matrix.yaml](conformance-matrix.yaml).
Keep both files in sync; the architecture guard `backend/tests/architecture/test_scim_conformance_matrix.py`
checks that the matrix, its cited tests and this companion agree.

## Status legend

- `implemented`: The requirement is implemented and exercised by the cited tests.
- `partial`: The requirement works for the documented scope, with a known gap named below.
- `not_supported`: The capability is deliberately not implemented or advertised.

## Summary by standard

| Standard | implemented | partial | not_supported | total |
|---|---:|---:|---:|---:|
| RFC 7643 | 4 | 0 | 0 | 4 |
| RFC 7644 | 14 | 0 | 7 | 21 |
| Deployment | 2 | 0 | 0 | 2 |
| **Total** | 20 | 0 | 7 | 27 |

## Non-goals


- `bulk` (`rfc7644-bulk`): No /Bulk endpoint; bulk.supported is false.
- `sorting` (`rfc7644-sorting`): No sortBy or sortOrder support; sort.supported is false and supplied sorting parameters are rejected 400 invalidValue.
- `etag` (`rfc7644-etag`): No ETag or meta.version; etag.supported is false and If-Match/If-None-Match are rejected 412.
- `me` (`rfc7644-me`): No /Me authenticated-subject alias.
- `search` (`rfc7644-search`): POST /.search returns 501 Not Implemented; search is not implemented and GET filters remain.
- `password-change` (`rfc7644-change-password`): changePassword.supported is false and SCIM never writes a local password.
- `per-tenant-tokens` (`rfc7644-per-tenant-tokens`): The static bearer (durable, hot-reloadable) and OAuth client credentials target one configured organisation; per-tenant tokens are not built in this single-organisation Beta scope.

## Known gaps

None. All previously documented known gaps are closed.

## RFC 7643

### rfc7643-resource-schemas (implemented)

- **Section:** RFC 7643 §4.1-§4.2, §7
- **Requirement:** User and Group resource schemas are published from the shared registry, with unimplemented attributes omitted.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_schema_registry.py::test_registry_lists_every_schema`
  - `backend/tests/unit/scim/test_scim_discovery.py::TestSchemasList::test_returns_scim_list_response_with_all_registry_schemas`
  - `backend/tests/unit/scim/test_scim_discovery.py::TestResourceTypes::test_list_returns_user_and_group_with_endpoints_schemas_and_meta`
  - `backend/tests/unit/scim/test_scim_discovery.py::TestDiscoveryWalk::test_service_provider_config_resource_types_then_schemas`
- **Note:** Schemas advertise User, Group and the EnterpriseUser extension from farna.scim.schema; schema and resource-type discovery are registry-derived.

### rfc7643-attributes (implemented)

- **Section:** RFC 7643 §2.2, §3.1, §4.1-§4.2
- **Requirement:** Core User and Group attributes, common attributes, attribute types and mutability rules are honoured.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_schema_registry.py::test_user_schema_declares_the_core_attribute_flags`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_echoes_all_persisted_attributes_and_extension`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_create_persists_and_echoes_every_user_attribute`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestInputValidation::test_create_user_read_only_attribute_is_ignored`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_case_varied_attribute_names_round_trip_on_create_and_replace`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_every_registry_attribute_remove_obeys_required_and_mutability`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_omits_explicitly_unassigned_attributes`
  - `backend/tests/unit/scim/test_scim_validation.py::test_canonicalize_resource_payload_canonicalises_user_and_extension_keys`
  - `backend/tests/unit/scim/test_scim_validation.py::test_canonicalize_resource_payload_canonicalises_group_member_keys`
  - `backend/tests/unit/scim/test_scim_validation.py::test_canonicalize_helpers_prefer_a_populated_duplicate_over_an_empty_one`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_normalize_emails_accepts_mixed_case_entry_keys_and_returns_canonical_keys`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_attributes_from_payload_extracts_mixed_case_nested_and_extension_keys`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_mixed_case_paths_and_value_objects_are_canonicalised`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_create_user_mixed_case_payload_persists_canonical_attributes`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_replace_user_mixed_case_payload_persists_canonical_attributes`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_patch_user_mixed_case_envelope_and_value_objects_persist_canonical_attributes`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_create_group_mixed_case_payload_persists_canonical_values`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_replace_group_mixed_case_payload_updates_canonical_values`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestMixedCaseWritePayloads::test_patch_group_mixed_case_envelope_and_member_value_objects`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_mixed_case_write_payloads_round_trip_canonical`
- **Note:** Core attributes, readOnly handling, case-insensitive attribute lookup, canonical response attribute-name case and PATCH remove-to-unassigned semantics (required/readOnly attributes return 400 mutability) are implemented. Create, replace and PATCH accept mixed-case attribute keys (including name/emails/members entries and extension objects/attributes) and persist and render canonical attribute names while leaving values unchanged.

### rfc7643-extension (implemented)

- **Section:** RFC 7643 §4.3
- **Requirement:** Enterprise User extension attributes and manager reference are supported.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_schema_registry.py::test_enterprise_extension_declares_the_supported_subset`
  - `backend/tests/unit/scim/test_scim_schema_registry.py::test_enterprise_manager_matches_rfc_7643_mutability_and_types`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_echoes_all_persisted_attributes_and_extension`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_manager_echoes_ref_and_omits_unresolved_display_name`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_get_user_manager_ref_is_echoed_without_display_name_when_not_a_member`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_projection_accepts_the_manager_ref_sub_attribute`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_extension_manager_ref_sets_the_stored_manager_value`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_round_trips_attributes_and_extension_paths`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_expands_the_extension_root_schema_urn`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_extension_root_rejects_invalid_embedded_schemas`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_extension_root_add_merges_replace_replaces_and_remove_unassigns`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_extension_root_patch_add_replace_remove_renders_consistently`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_extension_root_add_replace_remove_round_trips`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_manager_display_name_omitted_after_manager_removes_display_name`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_manager_display_name_omitted_when_manager_is_not_an_org_member`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_omits_manager_display_name_derived_from_user_name`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_keeps_manager_display_name_with_its_own_name`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_extension_root_manager_ref_excludes_user_name_fallback_display_name`
- **Note:** department, division, organization, employeeNumber, manager.value, manager.$ref and a resolved manager.displayName are stored and echoed; manager.$ref is the URI of the manager User resource whenever a manager value is stored and displayName is resolved only for an organisation member with a display name of its own (not merely the userName fallback); the exact extension schema URN is accepted as a PATCH path for add/replace/remove (remove unassigns the extension and its URN leaves schemas).

### rfc7643-meta (implemented)

- **Section:** RFC 7643 §3.1
- **Requirement:** Resource meta attributes carry resourceType, created, lastModified and location truthfully.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_echoes_all_persisted_attributes_and_extension`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_meta_block_is_accurate_and_carries_no_version`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_advances_last_modified_and_matches_follow_up_get`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_add_patch_advances_meta_last_modified`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_remove_patch_advances_meta_last_modified`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_replace_patch_advances_meta_last_modified`
  - `backend/tests/unit/scim/test_scim_discovery.py::TestSchemasList::test_each_schema_document_is_an_rfc_7643_schema_resource`
- **Note:** meta carries resourceType, created, lastModified and location; meta.version is omitted because ETags are not supported. A group's lastModified advances when its members are added, removed or replaced through PATCH (FAR-3658).

## RFC 7644

### rfc7644-discovery (implemented)

- **Section:** RFC 7644 §4
- **Requirement:** ServiceProviderConfig, /Schemas and /ResourceTypes discovery documents describe the implemented capabilities.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_discovery.py::TestDiscoveryWalk::test_service_provider_config_resource_types_then_schemas`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestServiceProviderConfig::test_capability_document_declares_unsupported_features`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestServiceProviderConfig::test_service_provider_config_returns_patch_supported`
  - `backend/tests/unit/scim/test_scim_discovery.py::TestSchemasList::test_publishes_registry_attributes_and_omits_unimplemented_ones`
- **Note:** Discovery advertises patch and filter with maxResults 100, and truthfully marks bulk, sort, etag and changePassword unsupported.

### rfc7644-authentication (implemented)

- **Section:** RFC 7644 §2
- **Requirement:** Bearer-token authentication, plan gating, token strength, failed-auth lockout and rate limiting are enforced.
- **Proving tests:**
  - `backend/tests/unit/auth/test_scim_auth.py::TestGetScimPrincipal::test_valid_token_with_default_org_id`
  - `backend/tests/unit/auth/test_scim_auth.py::TestScimTokenStrength::test_weak_tokens_are_identified`
  - `backend/tests/unit/auth/test_scim_auth.py::TestScimBootGuard::test_enabled_surface_refuses_a_weak_token`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestAuthenticationErrors::test_missing_token_is_a_scim_error_with_challenge`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestPlanGate::test_plan_gate_is_a_scim_error_not_a_problem_body`
  - `backend/tests/unit/api/test_rate_limiter_scim.py::TestScimPathAndBuckets::test_ceiling_exhaustion_returns_scim_429_with_retry_after`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_rotation_persists_encrypted_and_survives_restart_and_a_second_store`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_hydrated_override_drives_scim_auth_after_restart`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_decrypt_falls_back_to_fernet_key_old_during_rotation_window`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_durable_override_survives_fernet_key_rotation`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_durable_refresh_uses_the_persisted_rotation_in_a_fresh_process`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_is_ttl_cached_and_adopts_a_rotation_after_the_window`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_unauthenticated_scim_requests_never_trigger_the_override_store`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_locked_out_scim_traffic_does_not_open_a_session_per_request`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_fails_closed_503_for_a_bearer_scim_api_request`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_still_enforces_the_failed_auth_lockout`
  - `backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_still_enforces_the_request_ceiling`
- **Note:** One shared durable, hot-reloadable bearer targets an explicit organisation; token strength, failed-auth backoff and 429 Retry-After are enforced. The durable override refreshes through a bounded 5-second single-flight cache, is re-encrypted by Fernet key rotation, and fails closed 503 only after lockout/ceiling are enforced.

### rfc7644-filtering (implemented)

- **Section:** RFC 7644 §3.4.2.2
- **Requirement:** The SCIM filter grammar is parsed and evaluated for the supported User and Group attributes.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_filter.py::TestAcceptedGrammar::test_user_filter_parses`
  - `backend/tests/unit/scim/test_scim_filter.py::TestRejectedGrammar::test_malformed_filter_raises`
  - `backend/tests/unit/scim/test_scim_filter.py::TestUserFilterSemantics::test_user_filter_matches`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestFilterValidation::test_bad_user_filter_is_invalid_filter`
  - `backend/tests/unit/scim/test_scim_filter.py::TestStoredEmailFilterSemantics::test_emails_value_filter_matches_stored_entries`
  - `backend/tests/unit/scim/test_scim_filter.py::TestStoredEmailFilterSemantics::test_unassigned_emails_excludes_every_operator`
  - `backend/tests/unit/scim/test_scim_filter.py::TestStoredEmailFilterSemantics::test_postgresql_dialect_uses_jsonb_array_elements_and_sqlite_uses_json_each`
  - `backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_matches_stored_secondary_and_primary`
  - `backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_presence_and_negation`
  - `backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_respects_stored_list_fallback_and_unassigned`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_emails_filter_matches_every_stored_email_value`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_unassigned_emails_match_no_emails_value_filter`
  - `backend/tests/unit/scim/test_scim_filter.py::TestUserFilterSemantics::test_unassigned_attributes_do_not_match_derived_or_lifecycle_fallbacks`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_removed_attributes_do_not_match_filters`
- **Note:** eq, ne, co, sw, ew and pr combined with and, or, not and parentheses are evaluated on the allowed attributes, explicitly unassigned attributes do not match their former fallback values, and unsupported grammar is 400 invalidFilter. emails.value matches every stored SCIM email value (case-insensitively, on PostgreSQL jsonb_array_elements and the SQLite test dialect json_each), falls back to the account email only when no email list is stored, and matches nothing when emails is unassigned.

### rfc7644-sorting (not_supported)

- **Section:** RFC 7644 §3.4.2.3
- **Requirement:** Sorting query parameters (sortBy, sortOrder).
- **Proving tests:** none (capability is not supported)
- **Note:** sort.supported is false and discovery says so; sortBy and sortOrder are not implemented, and a request that supplies either is refused 400 invalidValue rather than silently returning an unsorted list.

### rfc7644-pagination (implemented)

- **Section:** RFC 7644 §3.4.2.4
- **Requirement:** startIndex/count pagination and truthful ListResponse totals.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestListUsers::test_list_users_returns_scim_list_response`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_count_above_max_is_clamped_to_max_results`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_non_positive_count_returns_no_resources_and_the_total`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_start_index_zero_is_treated_as_one`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_groups_count_above_max_is_clamped_to_max_results`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_groups_count_zero_is_accepted`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestPaginationEdgeCases::test_second_page_returns_empty`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_list_users_pagination_totals_and_exclusions_are_truthful`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_groups_list_pagination_uses_returned_count_and_excludes_deleted`
  - `backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_list_users_paging_totals_partial_last_page_and_exclusions`
  - `backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_groups_list_paging_excludes_deleted_and_reports_returned_count`
- **Note:** count is clamped to 0..100 (negative and zero return an empty page with the truthful totalResults), startIndex below 1 is normalized to 1, totalResults is the exact unpaged count, itemsPerPage is the returned page size, and exclusions apply before paging; only SCIM-deleted, service-principal and break-glass rows are excluded, a deactivated-but-visible user stays listed.

### rfc7644-attribute-projection (implemented)

- **Section:** RFC 7644 §3.4.2.5
- **Requirement:** GET read endpoints honour attributes and excludedAttributes response projection for Users and Groups, including list responses.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_projection_attributes_keeps_requested_and_core_context_only`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_projection_nested_sub_attributes_use_canonical_names_case_insensitively`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_projection_rejects_unknown_or_unsupported_attribute_paths`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_get_user_projection_honours_attributes_and_excluded_attributes`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_list_users_projection_honours_attributes_and_excluded_attributes`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_read_endpoints_reject_unknown_projection_path_with_invalid_path`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetGroup::test_projection_honours_attributes_and_excluded_attributes`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestListGroups::test_list_groups_projection_honours_attributes_and_excluded_attributes`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetGroup::test_group_read_endpoints_reject_unknown_projection_path_with_invalid_path`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_get_and_list_users_honour_attribute_projection`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_get_and_list_groups_honour_attribute_projection`
- **Note:** attributes includes requested paths plus schemas, id and meta; excludedAttributes removes optional attributes while preserving core context; nested sub-attributes and enterprise extension URN paths are supported; unknown or unsupported paths return 400 invalidPath; both parameters apply inclusion then exclusion; list responses keep their envelope.

### rfc7644-create (implemented)

- **Section:** RFC 7644 §3.3
- **Requirement:** Create Users and Groups, including externalId persistence and idempotent re-create.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestCreateUser::test_returns_201`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestCreateUser::test_create_user_with_existing_external_id_returns_existing_resource`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestCreateGroup::test_returns_201`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_user_create_is_idempotent_on_external_id`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_external_id_persists_is_idempotent_filtered_and_patchable`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestCrudCreate::test_create_over_a_deactivated_visible_membership_collides`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_clears_both_lifecycle_markers`
- **Note:** POST creates 201, a duplicate visible userName or displayName (live or deactivated active=false) is 409 uniqueness, a repeated externalId returns 200 with the existing visible resource, and a SCIM-deleted membership carrying the externalId is revived in place with 201.

### rfc7644-read (implemented)

- **Section:** RFC 7644 §3.4.1
- **Requirement:** Read a known resource and list Users and Groups.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetUser::test_returns_200`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetUser::test_deactivated_membership_get_is_200_with_active_false`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetUser::test_scim_deleted_membership_get_is_404_no_target`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestGetGroup::test_returns_200`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_then_get_is_404_no_target_and_list_excludes`
  - `backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_delete_then_get_404_list_excludes_filter_never_resurrects_and_repeat_delete_is_idempotent`
- **Note:** GET returns a resource for a visible membership (live, or deactivated with active=false) and 404 noTarget for unknown, SCIM-deleted, service or break-glass ids; list returns a SCIM ListResponse.

### rfc7644-replace (implemented)

- **Section:** RFC 7644 §3.5.1
- **Requirement:** PUT replaces writable attributes on Users and Groups.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestReplaceUser::test_returns_200`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestReplaceGroup::test_returns_200`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_replace_replaces_and_clears_absent_attributes`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_put_active_false_echoes_false_and_get_is_200_inactive`
  - `backend/tests/unit/scim/test_scim_validation.py::test_resource_request_ignores_read_only_attributes_on_create_or_replace`
- **Note:** PUT replaces writable attributes, clears absent externalId and stored attributes, deactivates on active=false (visible, active=false) and reactivates a deactivated membership on active=true.

### rfc7644-patch (implemented)

- **Section:** RFC 7644 §3.5.2
- **Requirement:** PATCH operation grammar, path parsing and application for Users and Groups.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_resolves_value_filter`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_operation_names_are_case_insensitive`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_recorded_okta_name_patch_applies_and_renders`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_recorded_entra_capitalised_replace_deactivates`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_unknown_path_is_400_invalid_path`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_round_trips_attributes_and_extension_paths`
  - `backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_valid_members_persist_viewer_and_echo_only_persisted`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_expands_the_extension_root_schema_urn`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_extension_root_rejects_invalid_values`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_emails_add_without_stored_list_uses_incoming_values`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_emails_add_without_stored_list_returns_only_the_added_emails`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_emails_add_without_stored_list_uses_only_added_values`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_okta_group_member_add_with_display_is_accepted`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_okta_group_rename_echoing_own_id_is_accepted`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_other_id_writes_are_still_mutability_errors`
- **Note:** add, replace and remove are case-insensitive, value filters, schema URN prefixes and the exact extension-root URN are parsed, and unknown or read-only paths return 400 invalidPath or mutability. PATCH add on emails appends only to the stored email list: the primary work address derived from userName is a rendering fallback, so an add against no stored list returns exactly the added values. A members entry may carry display, and a path-less add or replace may echo the target resource's own id; both are ignored.

### rfc7644-patch-extension-root (implemented)

- **Section:** RFC 7644 §3.5.2, RFC 7643 §4.3
- **Requirement:** The exact enterprise extension schema URN is a valid PATCH target for add, replace and remove.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_expands_the_extension_root_schema_urn`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_extension_root_rejects_invalid_embedded_schemas`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_extension_root_add_merges_replace_replaces_and_remove_unassigns`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_extension_root_patch_add_replace_remove_renders_consistently`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_extension_root_add_replace_remove_round_trips`
- **Note:** add merges supplied extension attributes, replace replaces the whole extension object, and remove unassigns every enterprise attribute; the extension object is rendered only when stored attributes remain and its URN appears in schemas only when the extension is present.

### rfc7644-patch-remove (implemented)

- **Section:** RFC 7644 §3.5.2.2
- **Requirement:** PATCH remove unassigns writable optional attributes and rejects required or readOnly attributes with 400 mutability.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_every_registry_attribute_remove_obeys_required_and_mutability`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_remove_active_marks_unassigned_without_deactivating`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_remove_optional_attributes_marks_each_unassigned_and_restores`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_remove_emails_value_filter_removing_last_entry_marks_unassigned`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_remove_name_sub_attribute_marks_sub_unassigned_until_remaining_cleared`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_remove_formatted_then_replace_other_name_sub_attribute_keeps_formatted_unassigned`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_add_name_object_after_removed_sub_attribute_keeps_other_sub_marker`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_add_empty_name_object_after_remove_keeps_name_unassigned`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_add_empty_emails_after_remove_keeps_emails_unassigned`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_restore_name_sub_attribute_clears_its_unassigned_marker`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_user_restore_name_sub_attribute_with_add_object_clears_its_unassigned_marker`
  - `backend/tests/unit/scim/test_scim_patch_engine.py::test_http_remove_optional_attributes_omits_them_from_the_patch_response`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_omits_explicitly_unassigned_attributes`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_unassigned_name_sub_attribute_renders_as_unassigned`
  - `backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_each_unassigned_name_sub_attribute_renders_as_null`
  - `backend/tests/unit/scim/test_scim_unassigned_migration.py::test_scim_unassigned_migration_adds_and_drops_the_nullable_jsonb_column`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_remove_unassigns_optional_user_attributes_and_restores_them`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_remove_name_sub_attribute_keeps_it_unassigned_after_other_part_change`
  - `backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_removed_attributes_do_not_match_filters`
- **Note:** required (userName, Group displayName) and readOnly (id, meta, groups) attributes answer 400 mutability; writable optional attributes (displayName, name and the name parts, active, emails) become explicitly unassigned without fallback re-derivation on remove (or an empty replace of name, a name part or emails) — top-level displayName/name/emails/active are omitted on the PATCH response and subsequent GET/list; a removed name sub-attribute renders as null within the remaining name object — are recorded in org_memberships.scim_unassigned, and are restored by a later add or replace.

### rfc7644-delete (implemented)

- **Section:** RFC 7644 §3.6
- **Requirement:** DELETE and lifecycle truth for deactivate, reactivate and delete.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_then_get_is_404_no_target_and_list_excludes`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_repeat_delete_is_an_idempotent_204_without_a_second_mutation`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_active_false_keeps_the_user_visible_and_inactive`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_active_true_revives_a_deactivated_membership`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_scim_deleted_user_is_absent_for_put_and_patch_by_id`
  - `backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_clears_both_lifecycle_markers`
  - `backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_recreate_with_external_id_clears_both_markers`
  - `backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_revive_never_lifts_an_operator_ban`
- **Note:** DELETE stamps deactivated_at and scim_deleted_at with 204 and repeat DELETE is idempotent; a membership is SCIM-deleted only while both markers are set (a non-SCIM reactivation can clear deactivated_at only while SCIM is not operating for the organisation, since the SCIM-managed lock refuses hand, SSO and invitation reactivation while it is, and makes it visible and live again; a later DELETE re-runs the guarded deactivation); active=false is visible with active=false, active=true reactivates a deactivated membership, a SCIM-deleted user is absent for GET/PUT/PATCH by id and revived only by POST (clearing both markers); effective active is the global account flag AND a live membership and never lifts an operator ban.

### rfc7644-bulk (not_supported)

- **Section:** RFC 7644 §3.7
- **Requirement:** Bulk operations (/Bulk).
- **Proving tests:** none (capability is not supported)
- **Note:** No /Bulk endpoint; bulk.supported is false.

### rfc7644-etag (not_supported)

- **Section:** RFC 7644 §3.14
- **Requirement:** Resource versioning with ETag and conditional requests.
- **Proving tests:** none (capability is not supported)
- **Note:** No ETag support and etag.supported is false; meta.version is omitted, and If-Match or If-None-Match on a User or Group resource request is refused 412 rather than silently ignored.

### rfc7644-errors (implemented)

- **Section:** RFC 7644 §3.12
- **Requirement:** Every SCIM failure uses the SCIM error envelope with a string status and scimType where applicable.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestErrorRenderer::test_status_is_a_string_and_the_schema_is_the_error_urn`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRouteFailures::test_unknown_user_is_404_no_target`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRouteFailures::test_duplicate_user_is_409_uniqueness`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRouteFailures::test_unsupported_patch_operation_is_400_invalid_syntax`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestSurfaceLevelErrors::test_search_is_a_scim_501_when_authenticated`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRequestValidationMapsTo400::test_malformed_json_is_400_invalid_syntax`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRateLimitMapping::test_a_429_carries_retry_after_and_the_scim_envelope`
  - `backend/tests/unit/scim/test_scim_provisioning.py::TestLastAdminGuardErrorMapping::test_last_admin_lockout_returns_409_with_guard_reason`
- **Note:** Errors use the urn:ietf:params:scim:api:messages:2.0:Error envelope with a string status and scimType where applicable, including auth, validation, uniqueness, PATCH and rate-limit failures.

### rfc7644-media-types (implemented)

- **Section:** RFC 7644 §3.1, §8.1
- **Requirement:** SCIM uses application/scim+json for responses and accepts JSON request bodies.
- **Proving tests:**
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestSuccessfulResponsesUseTheScimMediaType::test_discovery_200`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestSuccessfulResponsesUseTheScimMediaType::test_create_201`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestRequestContentTypesAccepted::test_accepts_scim_json_body`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestErrorRenderer::test_response_carries_the_media_type`
- **Note:** Success and error responses use application/scim+json; application/scim+json and application/json request bodies are accepted.

### rfc7644-me (not_supported)

- **Section:** RFC 7644 §3.11
- **Requirement:** /Me authenticated-subject alias.
- **Proving tests:** none (capability is not supported)
- **Note:** No /Me alias; SCIM authenticates as an organisation-scoped machine principal, not an individual user.

### rfc7644-search (not_supported)

- **Section:** RFC 7644 §3.4.3
- **Requirement:** Querying resources using HTTP POST (/.search).
- **Proving tests:** none (capability is not supported)
- **Note:** POST /.search is authenticated and returns 501 Not Implemented in the SCIM error envelope; filtering remains available through GET query parameters.

### rfc7644-change-password (not_supported)

- **Section:** RFC 7644 §4 (changePassword capability)
- **Requirement:** Password change capability.
- **Proving tests:** none (capability is not supported)
- **Note:** changePassword.supported is false; SCIM never writes a local password.

### rfc7644-per-tenant-tokens (not_supported)

- **Section:** RFC 7644 §6
- **Requirement:** Per-tenant token isolation for multi-tenant deployments.
- **Proving tests:** none (capability is not supported)
- **Note:** Authentication (durable, hot-reloadable static bearer or OAuth client credentials) serves one configured organisation; per-tenant tokens are not built in this single-organisation Beta scope.

## Deployment

### deployment-frontdoor-routing (implemented)

- **Section:** Deployment front door (RFC 7644 §3.2)
- **Requirement:** Shipped reverse proxies route /scim and /scim/ to the API instead of the SPA.
- **Proving tests:**
  - `backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_current_tree_passes`
  - `backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_registry_covers_every_real_front_door`
  - `backend/tests/architecture/test_scim_feature_switch.py::test_scim_router_and_paths_are_present_when_enabled`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestSurfaceLevelErrors::test_unknown_scim_path_is_a_scim_404`
- **Note:** Every shipped nginx and Caddy front door routes the bare /scim path and the /scim/ subtree to the backend with a dedicated rate-limit zone and body cap (proxying both, never redirecting or serving the SPA); the parity gate and router tests prove the static wiring, and the compose-backed front-door e2e also asserts bare /scim and /scim/ are SCIM 404 not redirects.

### deployment-native-single-port (implemented)

- **Section:** Deployment front door (native single-port installer)
- **Requirement:** An unmatched /scim path does not fall through to the SPA, including when SCIM is disabled.
- **Proving tests:**
  - `backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_is_a_json_404_not_the_spa_shell`
  - `backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_when_scim_disabled_is_the_problem_404`
  - `backend/tests/unit/api/test_spa_serving.py::test_non_api_paths_still_fall_back_to_the_spa_shell`
  - `backend/tests/unit/api/test_spa_static_files_405.py::test_scim_paths_are_not_served_the_spa_shell`
  - `backend/tests/unit/api/test_spa_static_files_405.py::test_root_deep_links_and_scim_lookalikes_still_serve_index`
  - `backend/tests/unit/api/test_spa_static_files_405.py::test_spa_deep_link_still_serves_index_html_for_get`
  - `backend/tests/architecture/test_scim_feature_switch.py::test_scim_router_and_paths_are_absent_by_default`
  - `backend/tests/unit/scim/test_scim_media_and_errors.py::TestSurfaceLevelErrors::test_unknown_scim_path_is_problem_details_when_feature_off`
- **Note:** Shipped reverse proxies route /scim to the API; on the native single-port installer the SPA fallback is excluded from the /scim path space (first segment equal to scim, not /scimfoo), so an unmatched /scim path answers 404 JSON/SCIM error rather than index.html whether SCIM is enabled or disabled, while / and ordinary SPA deep links still serve the shell.
