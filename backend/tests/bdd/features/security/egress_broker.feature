Feature: Egress Broker Tokens
  As a platform security administrator
  I want model provider credentials sealed host-side behind per-run broker tokens
  So that a job container never receives a provider credential

  Background:
    Given a fresh egress broker with signing key "bdd-egress-signing-key" at time "2026-01-02T03:04:05Z"

  Scenario: A minted token is scoped to its run, audience and org
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I verify the token for run "run-1" with audience "model-egress"
    Then the verification succeeds for run "run-1" and org "org-bdd"
    And the raw token is opaque and does not contain the provider credential

  Scenario: Host credentials sealed in the token resolve only on verification
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I resolve host credentials for run "run-1" with audience "model-egress"
    Then the resolved host credentials map "OPENCODE_API_KEY" to "sk-live-provider-secret"
    And the raw token is opaque and does not contain the provider credential

  Scenario: A token replayed for another run is denied and recorded
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I verify the token for run "run-2" with audience "model-egress"
    Then the token is denied with reason "wrong_run"
    And the denial ledger records "wrong_run"

  Scenario: A token presented for the wrong audience is denied and recorded
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I verify the token for run "run-1" with audience "other-audience"
    Then the token is denied with reason "wrong_audience"
    And the denial ledger records "wrong_audience"

  Scenario: An expired token is denied and recorded
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 60 seconds
    And the broker clock advances by 61 seconds
    When I verify the token for run "run-1" with audience "model-egress"
    Then the token is denied with reason "expired"
    And the denial ledger records "expired"

  Scenario: A tampered token is denied as invalid
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    And the token is tampered with
    When I verify the token for run "run-1" with audience "model-egress"
    Then the token is denied with reason "invalid_token"
    And the denial ledger records "invalid_token"

  Scenario: The container environment carries only the broker token and audience
    When I build the container egress environment for run "run-1" with provider credential "OPENAI_API_KEY" value "sk-live-provider-secret"
    Then the container environment exposes only the broker token and audience
    And the container environment does not contain "sk-live-provider-secret"
    And the container token resolves "OPENAI_API_KEY" to "sk-live-provider-secret"

  Scenario: The container guard rejects a provider credential environment variable
    When I inspect a container environment with "OPENAI_API_KEY" set to "sk-placeholder" and secret values "sk-placeholder"
    Then the container guard reports "env_name" on "OPENAI_API_KEY"
    And the container guard finding is on surface "environment"

  Scenario: The container guard rejects a provider secret value in a benign variable
    When I inspect a container environment with "CUSTOM_CONFIG" set to "token=sk-live-provider-secret" and secret values "sk-live-provider-secret"
    Then the container guard reports "secret_value" on "CUSTOM_CONFIG"
    And the container guard finding is on surface "environment"

  Scenario: The container guard rejects a provider secret value in a mounted file
    When I inspect a container file "/home/user/config.json" containing "sk-live-provider-secret" with secret values "sk-live-provider-secret"
    Then the container guard reports "secret_value" on "/home/user/config.json"
    And the container guard finding is on surface "files"

  Scenario: The OpenCode configuration routes the bound provider through the broker
    Given an existing OpenCode configuration routes model "opencode-go/demo"
    When I build the OpenCode egress config for credential "OPENCODE_API_KEY" with token "fecb1_bdd_token" and proxy base "http://broker.local/api/v1/egress/broker/run-1/proxy"
    Then the OpenCode config preserves model "opencode-go/demo" and provider "other"
    And the OpenCode provider "opencode-go" routes to "http://broker.local/api/v1/egress/broker/run-1/proxy/OPENCODE_API_KEY/v1" with apiKey "fecb1_bdd_token"
    And the OpenCode provider "opencode" routes to "http://broker.local/api/v1/egress/broker/run-1/proxy/OPENCODE_API_KEY/v1" with apiKey "fecb1_bdd_token"

  Scenario: The OpenCode configuration rejects a foreign provider apiKey
    Given an existing OpenCode configuration sets provider "openai" apiKey to "sk-foreign-key"
    When I build the OpenCode egress config expecting a credential leak guard for credential "OPENCODE_API_KEY"
    Then the OpenCode config guard rejects the provider apiKey

  Scenario: The proxy route redeems the token and injects the host-side credential
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I POST the broker proxy for run "run-1" credential "OPENCODE_API_KEY" upstream "v1/chat/completions" with the minted token
    Then the proxy responds with status 200
    And the upstream request targets "https://opencode.ai/zen/go/v1/chat/completions"
    And the upstream request injects header "Authorization" with "Bearer sk-live-provider-secret"
    And the upstream request does not contain the broker token
    And the proxy returns the upstream response body

  Scenario: The proxy route denies a token replayed from another run
    Given a broker token minted for run "run-1" with audience "model-egress" and TTL 900 seconds
    When I POST the broker proxy for run "run-2" credential "OPENCODE_API_KEY" upstream "v1/chat/completions" with the minted token
    Then the proxy responds with status 403
    And no upstream request is sent
    And the denial ledger records "wrong_run"
