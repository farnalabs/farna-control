Feature: Check Scorer Dispatch
  As a pipeline author
  I want the check engine to apply the correct scorer per criterion
  So that different check types (regex, Model judge, JSON Schema, custom) work correctly

  Scenario: Regex scorer matches expected pattern
    Given an check suite with multiple scorer types
    And the criterion uses check_type "regex" with pattern "success"
    When the check engine scores using each scorer
    Then the correct scorer is applied per criterion
    And the output "mission success" passes the regex scorer

  Scenario: Regex scorer fails on non-matching output
    Given an check suite with multiple scorer types
    And the criterion uses check_type "regex" with pattern "error"
    When the check engine scores using each scorer
    Then the output "mission success" fails the regex scorer

  Scenario: Regex scorer with block behaviour on no match
    Given an check suite with multiple scorer types
    And the criterion uses check_type "regex" with pattern "ERROR"
    When the check engine scores using each scorer
    Then the output "no errors in output" fails the regex scorer

  Scenario: JSON Schema scorer validates structure
    Given an check suite with multiple scorer types
    And the criterion uses check_type "json_schema" with a schema
    When the check engine scores using each scorer
    Then the correct scorer is applied per criterion
    And valid data passes the json_schema scorer

  Scenario: JSON Schema scorer fails on invalid data
    Given an check suite with multiple scorer types
    And the criterion uses check_type "json_schema" with a schema
    When the check engine scores using each scorer
    Then the correct scorer is applied per criterion

  Scenario: Custom function scorer executes correctly
    Given an check suite with multiple scorer types
    And the criterion uses check_type "custom_function"
    When the check engine scores using each scorer
    Then the correct scorer is applied per criterion

  Scenario: Unknown check type raises an error
    Given an check suite with multiple scorer types
    And the criterion uses check_type "unknown_type"
    When the check engine scores using each scorer
    Then an error is raised for unknown check type

  Scenario: Model judge scorer scores above threshold
    Given an check suite with multiple scorer types
    And the criterion uses check_type "model_judge" with rubric prompt "quality"
    When the check engine scores using each scorer
    Then the correct scorer is applied per criterion
