Feature: Assistant tool surface has no UI navigation or interaction
  The Assistant has no browser automation, permission prompt, or UI-driving
  capability. It advertises only MCP tool definitions, and a model call for a
  removed navigation or browser-driving tool fails fast instead of executing.

  Scenario: Assistant advertises no navigation or UI-driving tools
    When the assistant builds its navigation tool definitions
    Then no navigation or UI-driving tools are advertised

  Scenario: A get_manifest tool call is refused
    When the LLM emits a "get_manifest" tool call with path "/admin/pipelines"
    Then the backend refuses the tool call for "get_manifest"

  Scenario: A browser-driving tool call is refused
    When the LLM emits a "click" tool call with no path
    Then the backend refuses the tool call for "click"
