Feature: Node Category Deletion
  As an organisation operator
  I want deleting a node category to succeed even when a pipeline node still
  carries a legacy category reference
  So that retired per-node references never block category deletion

  Scenario: A node category is deleted
    Given I am an operator of org "acme"
    And a node category exists
    When I delete the node category
    Then the response status is 204
    And the node category is deleted

  Scenario: A node category with a legacy pipeline node reference is deleted
    Given I am an operator of org "acme"
    And a node category exists
    And pipeline "Onboarding flow" has a node using the node category
    When I delete the node category
    Then the response status is 204
    And the node category is deleted

  Scenario: A viewer cannot delete a node category
    Given I am a viewer of org "acme"
    And a node category exists
    When I delete the node category
    Then the response status is 403
