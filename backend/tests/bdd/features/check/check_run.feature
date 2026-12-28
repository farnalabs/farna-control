Feature: Check Run
  As a pipeline author
  I want to run evaluation suites against my pipeline
  So that I can measure quality and catch regressions

  Scenario: Trigger an check run
    Given pipeline "my-pipeline" has check suite "basic-suite"
    When the check suite trigger fires
    Then the check run starts with status "pending"

  Scenario: Check run scores cases
    Given an check run with 3 test cases
    When the check engine processes all cases
    Then each case has a score
    And the check run has an aggregate score

  Scenario: Check run below threshold does not pass
    Given an check suite with pass_threshold 0.8
    And an check run whose case scored 0.65
    When the check run completes
    Then the check run status is "completed"
    And no case passed the check

  Scenario: Check results are visible in the UI
    Given a completed check run with scores
    When I navigate to the check results page
    Then I see per-case scores and the aggregate
