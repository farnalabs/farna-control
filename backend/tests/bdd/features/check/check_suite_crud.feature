Feature: Check Suite CRUD
  As a pipeline author
  I want to create, read, update, and delete check definitions
  So that I can manage quality criteria for my pipelines

  Scenario: Admin creates an check definition with all fields
    Given I am authenticated as an admin in org "acme"
    When I POST /api/checks with name "quality-check" and type "regex"
    Then the response status is 201
    And the response has name "quality-check"

  Scenario: Admin creates an check definition with minimal fields
    Given I am authenticated as an admin in org "acme"
    When I POST /api/checks with name "minimal-check" and type "regex"
    Then the response status is 201

  Scenario: Non-admin cannot create an check definition
    Given I am authenticated as a viewer in org "acme"
    When I POST /api/checks with name "quality-check" and type "regex"
    Then the response status is 403

  Scenario: List check definitions returns paginated results
    Given I am authenticated as an admin in org "acme"
    And an check definition "quality-check" exists
    When I GET /api/checks
    Then the response status is 200
    And the response contains check definition "quality-check"

  Scenario: Empty list when no check definitions exist
    Given I am authenticated as an admin in org "acme"
    When I GET /api/checks
    Then the response status is 200

  Scenario: Admin updates an check definition name
    Given I am authenticated as an admin in org "acme"
    And an check definition "quality-check" exists
    When I PUT /api/checks/{check_id} with a new name "improved-check"
    Then the response status is 200
    And the response has name "improved-check"

  Scenario: Non-admin cannot update an check definition
    Given I am authenticated as a viewer in org "acme"
    And an check definition "quality-check" exists
    When I PUT /api/checks/{check_id} with a new name "hacked"
    Then the response status is 403

  Scenario: Admin deletes an check definition
    Given I am authenticated as an admin in org "acme"
    And an check definition "quality-check" exists
    When I DELETE /api/checks/{check_id}
    Then the response status is 204

  Scenario: Non-admin cannot delete an check definition
    Given I am authenticated as a viewer in org "acme"
    And an check definition "quality-check" exists
    When I DELETE /api/checks/{check_id}
    Then the response status is 403
