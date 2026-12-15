Feature: Regex Check
  As a pipeline author
  I want to validate agent output against a regex pattern
  So that I can enforce structural or content constraints

  Background:
    Given I am authenticated as an admin in org "acme"

  Scenario: Regex pattern matches output field
    Given node "test-writer" has a regex check "has-assertions"
    And the check config has pattern "assert .+"
    And the check config has field "code"
    When the node outputs {"code": "def test_foo(): assert result == 42"}
    Then the check result has passed true
    And the check result has score 1.0

  Scenario: Regex pattern does not match output field
    Given node "test-writer" has a regex check "has-assertions"
    And the check config has pattern "assert .+"
    And the check config has field "code"
    When the node outputs {"code": "def test_foo(): pass"}
    Then the check result has passed false
    And the check result has score 0.0

  Scenario: Regex check on a nested field
    Given node "doc-generator" has a regex check "contains-title"
    And the check config has pattern "## .+"
    And the check config has field "content"
    When the node outputs {"content": "## Overview\nThis is a document"}
    Then the check result has passed true
    And the check result has score 1.0

  Scenario: Regex check with block behaviour on no match
    Given node "formatter" has a regex check "no-todos"
    And the check config has pattern "TODO|FIXME"
    And the check config has field "code"
    And the check has failure_behaviour "block"
    When the node outputs {"code": "def implement(): pass"}
    Then the check result has passed false
    And the check result has score 0.0
    And an CheckBlockedError is raised

  Scenario: Regex check with warn behaviour on no match
    Given node "formatter" has a regex check "no-todos"
    And the check config has pattern "TODO|FIXME"
    And the check config has field "code"
    And the check has failure_behaviour "warn"
    When the node outputs {"code": "def implement(): pass"}
    Then the check result has passed false
    And the check result has score 0.0
    And a warning is logged
    And pipeline execution continues

  Scenario: Regex check with missing config returns failed
    Given node "test-writer" has a regex check "bad-config"
    When the node outputs {"code": "def test_foo(): pass"}
    And the check config is missing "pattern"
    Then the check result has passed false
    And the check result has score 0.0

  Scenario: Regex pattern matches anywhere in the field value
    Given node "doc-generator" has a regex check "contains-error"
    And the check config has pattern "error|fail"
    And the check config has field "summary"
    When the node outputs {"summary": "Pipeline completed with zero errors"}
    Then the check result has passed true

  Scenario: Regex check field is coerced to string
    Given node "data-processor" has a regex check "numeric-output"
    And the check config has pattern "^\d+$"
    And the check config has field "count"
    When the node outputs {"count": 42}
    Then the check result has passed true
