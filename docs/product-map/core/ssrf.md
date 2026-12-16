---
id: feat-core-ssrf
prd: N/A
adr:
  - ADR 025 (generic-rest-integration-connector)
code:
  - backend/src/farna/core/ssrf.py
unit-tests:
  - backend/tests/unit/core/test_ssrf.py
  - backend/tests/unit/model_backends/test_model_backend_egress_gate.py
bdd:
  - backend/tests/bdd/features/security/ssrf_guard.feature
depends-on: []
status: covered
---

# SSRF-safe Outbound URL Validation

The shared SSRF guard for every outbound network hop in Farna Control - blocks
private / loopback / link-local / cloud-metadata / CGNAT targets via DNS
resolution, and owns the *pinned-IP* connection transport that closes the
DNS-rebinding window a validate-then-connect pattern leaves open. Consumed by
the SSO test-connection path (`admin_sso.py`), notification delivery
(`notifications.py`), observability test hooks (`observability.py`),
error-forwarder config (``error_forwarder_config.py``), the library-sync client
and the REST connector composition root (ADR 025). Infra-only surface - no UI
route, so it is tracked here rather than in the manifest registry.

## Behaviors

- [x] Strict URL pre-parsing before any resolution: rejects non-http(s)
      schemes, embedded userinfo credentials, missing hostname, and
      odd/out-of-range ports
      <!-- behaviour: ssrf-01 | tests: backend/tests/unit/core/test_ssrf.py::test_non_http_scheme_raises, backend/tests/unit/core/test_ssrf.py::test_missing_hostname_raises, backend/tests/unit/core/test_ssrf.py::test_public_ip_with_userinfo_rejected, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_rejects_userinfo, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_rejects_odd_ports -->
- [x] Canonical IP literals are validated directly (no DNS); private /
      internal / metadata literal targets fail closed with an actionable
      ValueError
      <!-- behaviour: ssrf-02 | tests: backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_blocks_private_literal_ips, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_accepts_public_literal_ips_without_dns, backend/tests/unit/core/test_ssrf.py::test_ipv6_loopback_blocked, backend/tests/unit/core/test_ssrf.py::test_ipv6_link_local_blocked, backend/tests/unit/core/test_ssrf.py::test_ipv6_unique_local_blocked, backend/tests/unit/core/test_ssrf.py::test_ipv6_public_accepted_without_dns -->
- [x] Non-canonical IP-literal encodings the resolver may reinterpret
      (decimal/hex integers, octal, abbreviated/overlong dotted-numeric,
      scope/percent-encoded zone ids) are rejected before reaching DNS
      <!-- behaviour: ssrf-03 | tests: backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_rejects_noncanonical_ip_encodings, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_syntax_rejects_noncanonical_encodings, backend/tests/unit/core/test_ssrf.py::test_decimal_integer_ipv4_loopback_blocked, backend/tests/unit/core/test_ssrf.py::test_hex_integer_ipv4_loopback_blocked, backend/tests/unit/core/test_ssrf.py::test_dotted_octal_ipv4_loopback_blocked, backend/tests/unit/core/test_ssrf.py::test_encode_percent_host_is_fail_closed -->
- [x] A hostname that resolves to **any** blocked address is refused
      (fail-closed across the whole resolved set, IPv4 and IPv6)
      <!-- behaviour: ssrf-04 | tests: backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_blocks_hostname_resolving_to_internal, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_async_fails_closed_if_any_ip_blocked, backend/tests/unit/core/test_ssrf.py::test_hostname_resolving_to_any_internal_address_blocked, backend/tests/unit/core/test_ssrf.py::test_hostname_resolving_to_internal_ipv6_blocked -->
- [x] An empty resolution fails closed with a clear error - never a
      usable ``ips[0]`` IndexError crash
      <!-- behaviour: ssrf-05 | tests: backend/tests/unit/core/test_ssrf.py::test_empty_resolution_raises_value_error_not_index_error, backend/tests/unit/core/test_ssrf.py::test_empty_resolution_sync_fails_closed, backend/tests/unit/core/test_ssrf.py::test_hostname_resolving_to_nothing_fails_closed -->
- [x] DNS resolution is bounded (``SSRF_DNS_TIMEOUT``, default 10s); a
      hung or failed resolver fails closed rather than stalling the caller
      <!-- behaviour: ssrf-06 | tests: backend/tests/unit/core/test_ssrf.py::test_dns_resolution_timeout_fails_closed, backend/tests/unit/core/test_ssrf.py::test_dns_resolution_sync_timeout_fails_closed, backend/tests/unit/core/test_ssrf.py::test_dns_resolution_failure_is_fail_closed -->
- [x] Hard NON-NEGOTIABLE blocked floor: link-local, multicast, IPv6
      site-local, AWS/GCP/Azure link-local metadata, CGNAT, benchmarking,
      current-network and Aliyun metadata ranges are blocked **before** any
      allowlist is consulted. Loopback is deliberately **not** in the floor:
      it is blocked by default but remains allowlistable so a self-hosted
      deployment can reach a localhost model backend via
      ``SSRF_ALLOW_PRIVATE_RANGES`` (`ssrf.py` `_is_blocked_ip`)
      <!-- behaviour: ssrf-07 | tests: backend/tests/unit/core/test_ssrf.py::test_ipv6_site_local_and_multicast_blocked, backend/tests/unit/core/test_ssrf.py::test_aws_imds_ipv6_is_non_negotiable_even_when_ula_allowlisted, backend/tests/unit/core/test_ssrf.py::test_metadata_floor_applies_to_tenant_allowlist, backend/tests/unit/core/test_ssrf.py::test_allowlist_metadata_range_still_blocked, backend/tests/unit/core/test_ssrf.py::test_allowlist_can_allow_loopback_but_not_metadata, backend/tests/unit/core/test_ssrf.py::test_ipv6_link_local_allowlist_still_blocked -->
- [x] A configurable private-range allowlist (global
      ``SSRF_ALLOW_PRIVATE_RANGES`` + tenant-scoped ``allow_networks``
      overlay) may permit other private CIDRs, but can never weaken the
      hard floor; invalid entries are logged and skipped instead of failing
      config
      <!-- behaviour: ssrf-08 | tests: backend/tests/unit/core/test_ssrf.py::test_allowlist_allows_matching_private_range, backend/tests/unit/core/test_ssrf.py::test_allowlist_multiple_cidrs, backend/tests/unit/core/test_ssrf.py::test_allowlist_invalid_entry_logged_and_other_cidrs_apply, backend/tests/unit/core/test_ssrf.py::test_allowlist_honours_runtime_env_change, backend/tests/unit/core/test_ssrf.py::test_allowlist_metadata_range_still_blocked -->
- [x] Model-backend save validation uses the operator-managed global policy for
      literal private targets while hostname resolution stays at the runtime
      pinned-client boundary; connector ``allowed_hosts`` remains a separate
      hostname restriction rather than private-IP authorization
      <!-- behaviour: ssrf-09 | tests: backend/tests/unit/model_backends/test_model_backend_egress_gate.py::test_backend_construction_raises_for_blocked_base_url, backend/tests/unit/model_backends/test_model_backend_egress_gate.py::test_localhost_default_backends_blocked_until_allowlisted, backend/tests/unit/model_backends/test_model_backend_egress_gate.py::test_hostname_resolving_to_private_address_is_blocked, backend/tests/unit/model_backends/test_model_backend_egress_gate.py::test_hub_custom_base_url_still_goes_through_the_ssrf_gate -->
- [x] Tenant-scoped ``allow_networks`` layers on top of the global base,
      deduplicated, so a single ``is this address permitted?`` path serves
      every enforcement site
      <!-- behaviour: ssrf-10 | tests: backend/tests/unit/core/test_ssrf.py::test_tenant_scoped_allowlist_override_async, backend/tests/unit/core/test_ssrf.py::test_tenant_scoped_allowlist_layers_on_global, backend/tests/unit/core/test_ssrf.py::test_tenant_allowlist_does_not_weaken_loopback, backend/tests/unit/core/test_ssrf.py::test_sync_pinned_transport_forwards_allow_networks -->
- [x] Sync validation (``validate_outbound_url``, Pydantic validators /
      sync call sites) and async validation
      (``validate_outbound_url_async``, non-blocking ``loop.getaddrinfo``)
      <!-- behaviour: ssrf-11 | tests: backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_async_blocks_literal_ip, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_async_resolves_and_blocks_internal, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_async_accepts_public_hostname, backend/tests/unit/core/test_ssrf.py::test_validate_outbound_url_accepts_hostname_resolving_to_public -->
- [x] Pinned transport - ``resolve_pinned_ip`` /
      ``pinned_async_transport`` / ``pinned_async_client`` and the synchronous
       ``pinned_http_transport_sync`` / ``pinned_http_client_sync`` factories resolve and
      validate once, then force the TCP connection to the validated
      address while keeping the **original** hostname for TLS SNI and
      certificate verification (the URL is never rewritten to the IP)
      <!-- behaviour: ssrf-12 | tests: backend/tests/unit/core/test_ssrf.py::test_pinned_transport_connects_to_pinned_validated_ip, backend/tests/unit/core/test_ssrf.py::test_pinned_transport_sni_matches_hostname, backend/tests/unit/core/test_ssrf.py::test_pin_map_holds_full_ip_set, backend/tests/unit/core/test_ssrf.py::test_pinned_async_transport_pins_all_resolved_ips, backend/tests/unit/core/test_ssrf.py::test_pinned_async_client_full_composition, backend/tests/unit/core/test_ssrf.py::test_sync_pinned_client_uses_pinned_path_end_to_end -->
- [x] Redirects default to not-followed; a redirect hop to an unpinned
      host raises ``UnpinnedHostError`` (fail-closed, never connect to an
      unvalidated destination)
      <!-- behaviour: ssrf-13 | tests: backend/tests/unit/core/test_ssrf.py::test_pinned_client_defaults_to_no_redirects, backend/tests/unit/core/test_ssrf.py::test_redirect_to_internal_is_blocked_when_revalidated, backend/tests/unit/core/test_ssrf.py::test_pinned_transport_refuses_unpinned_host, backend/tests/unit/core/test_ssrf.py::test_sync_pinned_transport_rejects_unpinned_host -->
- [x] Host keys are normalized (lowercased, trailing dot stripped) so a
      ``rebind.example.`` host pins against the same key validation
      produced, without changing SNI/cert hostname
      <!-- behaviour: ssrf-14 | tests: backend/tests/unit/core/test_ssrf.py::test_trailing_dot_host_still_pins, backend/tests/unit/core/test_ssrf.py::test_hostname_normalized_before_resolution -->
- [x] ``trust_env=False`` is the safe default for the pinned transport (a
      trusted proxy would re-resolve the target server-side and defeat
      pinning); explicitly opting into proxy trust with a proxy env var
      present logs a loud warning
      <!-- behaviour: ssrf-15 | tests: backend/tests/unit/core/test_ssrf.py::test_default_trust_env_is_false_when_unset, backend/tests/unit/core/test_ssrf.py::test_default_trust_env_true_when_enabled, backend/tests/unit/core/test_ssrf.py::test_transport_default_trust_env_ignores_proxy_env, backend/tests/unit/core/test_ssrf.py::test_transport_default_trust_env_honours_proxy_when_set, backend/tests/unit/core/test_ssrf.py::test_transport_explicit_trust_env_overrides_setting, backend/tests/unit/core/test_ssrf.py::test_sync_pinned_client_honours_explicit_trust_env -->
- [x] Pinned hosts are re-resolved after ``SSRF_RESOLVE_TTL`` (default
      300s) so a decommissioned or changed IP self-heals without a restart;
      proxy environment variables are honored only when
      ``SSRF_TRUST_PROXY`` is enabled
      <!-- behaviour: ssrf-16 | tests: backend/tests/unit/core/test_ssrf.py::test_stale_ip_re_resolves_on_ttl, backend/tests/unit/core/test_ssrf.py::test_connect_error_re_resolves_and_retries_fresh, backend/tests/unit/core/test_ssrf.py::test_sync_stale_ip_re_resolves_on_ttl, backend/tests/unit/core/test_ssrf.py::test_sync_ttl_zero_skips_re_resolve, backend/tests/unit/core/test_ssrf.py::test_pinned_transport_proxy_env_ignored_by_default, backend/tests/unit/core/test_ssrf.py::test_pinned_transport_honks_on_proxy_trust_with_env -->

## Known Gaps

- **Pinning rides a private httpcore seam.** ``_PinnedAsyncNetworkBackend``
  is installed by overriding httpcore's private ``_pool._network_backend``
  attribute; if a future httpcore version stops routing that attribute into
  connection creation, pinning would silently drop - the module offers an
  **opt-in** runtime guard (``loudness_guard=True`` → ``PinDroppedError``)
  that makes that un-pin loud where enabled; it defaults to off and is not a
  public API contract. The synchronous client uses the same pinned network
  backend seam, and its unsupported-host refusal is covered by unit tests.

## QA History

- 2026-12-12: **Improve Architecture product-map walk** - bound all sixteen
  ticked behaviours to named proving tests, replacing the `tests: none` markers
  and clearing the sixteen frozen baseline entries. Fifteen bind to
  `backend/tests/unit/core/test_ssrf.py`; `ssrf-09` (model-backend save
  validation) binds to `backend/tests/unit/model_backends/test_model_backend_egress_gate.py`.
  The entry derives `covered` from a fully bound checklist with no frozen
  behaviours and no weak (module-only) bindings; the known private-httpcore-pin
  gap below is unaffected.

- 2026-10-10: **qa-iterate product-map pass** - corrected the hard-floor
  behavior line: loopback is blocked by default but is deliberately
  **allowlistable** (`_is_blocked_ip` consults `SSRF_ALLOW_PRIVATE_RANGES` before
  the private fall-through), so it does not belong in the non-negotiable floor.
  Also noted the `loudness_guard` un-pin guard is opt-in (default off). Status:
  covered.

- 2026-09-18: **product-map review pass** - closed the
  tracked "No BDD feature files" gap. Registered ``security/ssrf_guard.feature``
  into the executing BDD suite (``steps/test_ssrf_guard.py``), driving the real
  ``farna.core.ssrf`` seams - literal-IP fail-closed blocking (loopback /
  private / link-local metadata / CGNAT / Aliyun metadata / current-network),
  pre-DNS syntax rejection (scheme, userinfo, hostname, port, non-canonical IP
  literals), injected-resolution sync/async validation including the any-blocked
  and empty-resolution fail-closed semantics, the global + tenant-scoped
  allowlists with the non-negotiable floor, ``resolve_pinned_ip`` target shape
  (original hostname + full validated IP set), the pinned transport's
  ``UnpinnedHostError`` refusal, and the pinned-client ``transport``-kwarg
  rejection - all network-free. ``_ORPHANED_BDD_FEATURES`` stays empty.
  The private-httpcore-seam gap above remains tracked.

- 2026-08-27: **product-map review pass** - entry added to
  close the feature-graph gap for a shipped infra-only surface whose tests
  and call sites were previously invisible to the product map. Behaviors
  verified against ``backend/src/farna/core/ssrf.py`` and the 73-test-function
  ``backend/tests/unit/core/test_ssrf.py`` suite; consumers confirmed in
  ``admin_sso.py``, ``notifications.py``, ``observability.py``,
  ``error_forwarder_config.py`` and the ADR 025
  composition root. Status: covered.
