Feature: Check Gate Enforcement
  As a pipeline operator
  I want check gates to either block the pipeline or warn on failure
  So that I can control quality enforcement severity

  Background:
    Given I am authenticated as an admin in org "acme"

  Scenario: Block behaviour raises CheckBlockedError when regex does not match
    Given node "code-reviewer" has a regex check "no-secrets"
    And the check config has pattern "API_KEY|SECRET"
    And the check config has field "output"
    And the check has failure_behaviour "block"
    When the node outputs {"output": "Use config from env"}
    And the check engine evaluates the output
    Then an CheckBlockedError is raised with detail "no-secrets"
    And the run status transitions to "check_failed"

  Scenario: Block behaviour transitions run to check_failed
    Given node "code-reviewer" has a regex check "no-secrets"
    And the check has failure_behaviour "block"
    When the check engine raises CheckBlockedError
    Then the pipeline executor catches the error
    And the run status transitions to "check_failed"
    And the error_code is "check.blocked"

  Scenario: Warn behaviour logs but does not halt when regex does not match
    Given node "code-reviewer" has a regex check "no-secrets"
    And the check config has pattern "API_KEY|SECRET"
    And the check config has field "output"
    And the check has failure_behaviour "warn"
    When the node outputs {"output": "Use config from env"}
    And the check engine evaluates the output
    Then a warning is logged
    And pipeline execution continues
    And the run does not transition to "check_failed"

  Scenario: Suite-level pass threshold blocks on aggregate
    Given pipeline "quality-pipe" has check suite "release-suite"
    And the suite has pass_threshold 0.8
    And 3 of 5 checks pass
    And the aggregate score is 0.6
    When the run completes
    Then the final status is "failed"
    And the error_code is "check_suite_blocked"

  Scenario: Suite-level pass threshold passes on aggregate
    Given pipeline "quality-pipe" has check suite "release-suite"
    And the suite has pass_threshold 0.8
    And 5 of 5 checks pass
    And the aggregate score is 0.92
    When the run completes
    Then the final status is "complete"
    And no suite-level error is raised

  Scenario: Block failure is recorded in AuditEvent
    Given node "code-reviewer" has a regex check "no-secrets"
    And the check has failure_behaviour "block"
    When the check engine raises CheckBlockedError
    Then an AuditEvent is written
    And the event type is "check_blocked"
    And the event includes the check name and detail

  Scenario: Multiple checks on one node all must pass
    Given node "code-reviewer" has checks "no-secrets, has-tests, style-check"
    And all three checks have failure_behaviour "block"
    When the node outputs {"output": "def foo(): pass"}
    And check "no-secrets" passes
    And check "has-tests" fails
    Then CheckBlockedError is raised on "has-tests"
    And remaining checks are not evaluated
