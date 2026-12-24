Feature: First-run onboarding readiness and dismissal
  As a new user with a freshly created organisation
  I want a first-run readiness read and a per-account wizard dismissal
  So that the first-run wizard shows only when I can complete a step and stays hidden after I skip it

  Background:
    Given a fresh first-run readiness state
    And I am authenticated as an admin in org "default"

  Scenario: A pristine organisation is offered the first-run wizard
    When I GET the first-run readiness
    Then the response status is 200
    And the readiness reports should_show true for model_backend and pipeline
    And the readiness reports a not_ready runner without gating the wizard

  Scenario: Dismissing the wizard hides it for that caller
    When I dismiss the first-run wizard
    Then the response status is 200
    And a subsequent first-run readiness read reports dismissed true and should_show false

  Scenario: A caller who cannot complete any step is not shown the wizard
    Given the caller cannot complete any first-run step
    When I GET the first-run readiness
    Then the response status is 200
    And the readiness reports should_show false with no actionable steps
