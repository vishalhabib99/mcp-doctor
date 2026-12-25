from pathlib import Path
from textwrap import dedent

from mcp_doctor.analyzer import analyze_repo
from mcp_doctor.go_analyzer import GO_AVAILABLE, find_go_tools

import pytest

pytestmark = pytest.mark.skipif(not GO_AVAILABLE, reason="tree_sitter_go not installed")


def write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(dedent(content), encoding="utf-8")
    return p


def test_struct_tag_inferred_schema_fully_documented(tmp_path):
    write(tmp_path, "server.go", """
        package main

        type greetArgs struct {
            Name string `json:"name" jsonschema:"the person to greet"`
        }

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "greet",
                Description: "Says hi to someone",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args greetArgs) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.name == "greet"
    assert tool.param_count == 1
    checks = {i.check for i in tool.issues}
    assert "description" not in checks
    assert "param_docs" not in checks


def test_struct_tag_partially_undocumented(tmp_path):
    write(tmp_path, "server.go", """
        package main

        type searchArgs struct {
            Query string `json:"query" jsonschema:"search terms"`
            Limit int    `json:"limit,omitempty"`
        }

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "search",
                Description: "Search for something",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args searchArgs) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 2
    param_issue = next(i for i in tool.issues if i.check == "param_docs")
    assert "1/2" in param_issue.message


def test_no_args_tool_has_zero_params(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "check_status",
                Description: "Checks the current status",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args any) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 0
    assert not any(i.check == "param_docs" for i in tool.issues)


def test_explicit_input_schema_is_checked(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "list_alerts",
                Description: "List dependabot alerts in a repository",
                InputSchema: &jsonschema.Schema{
                    Type: "object",
                    Properties: map[string]*jsonschema.Schema{
                        "owner": {Type: "string", Description: "The owner of the repository."},
                        "repo":  {Type: "string"},
                    },
                },
            }, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 2
    param_issue = next(i for i in tool.issues if i.check == "param_docs")
    assert "1/2" in param_issue.message
    assert "input-schema properties" in param_issue.message


def test_missing_description_flagged(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name: "no_desc_tool",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args any) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert any(i.check == "description" for i in tool.issues)


def test_dynamic_tool_name_is_skipped_not_crashed(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            for _, t := range tools {
                mcp.AddTool(server, &mcp.Tool{
                    Name:        t.Name,
                    Description: t.Description,
                }, t.Handler)
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_named_handler_function_is_resolved(tmp_path):
    write(tmp_path, "server.go", """
        package main

        type pingArgs struct {
            Message string `json:"message" jsonschema:"the message to echo"`
        }

        func handlePing(ctx context.Context, req *mcp.CallToolRequest, args pingArgs) (*mcp.CallToolResult, any, error) {
            return nil, nil, nil
        }

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "ping",
                Description: "Echoes a message back",
            }, handlePing)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 1
    assert not any(i.check == "param_docs" for i in tool.issues)


def test_same_struct_name_declared_twice_is_not_resolved(tmp_path):
    write(tmp_path, "a.go", """
        package main

        type argsType struct {
            X string `json:"x" jsonschema:"documented in file a"`
        }
        """)
    write(tmp_path, "b.go", """
        package main

        type argsType struct {
            Y string
        }

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "ambiguous_tool",
                Description: "Uses an ambiguous struct name",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args argsType) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 0
    assert not any(i.check == "param_docs" for i in tool.issues)


def test_go_test_files_are_skipped(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "real_tool",
                Description: "A real tool",
            }, handler)
        }
        """)
    write(tmp_path, "server_test.go", """
        package main

        func TestSomething() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "test_only_tool",
                Description: "Should not be counted",
            }, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert findings[0].name == "real_tool"


def test_analyze_repo_includes_go_tools(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "x",
                Description: "Does x thing",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args any) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    (tmp_path / "go.mod").write_text("module x\n\ngo 1.22\n")
    (tmp_path / "README.md").write_text("# x\n\nHas x tool.")
    (tmp_path / "LICENSE").write_text("MIT")
    report = analyze_repo(tmp_path)
    assert len(report.tools) == 1
    assert report.tools[0].name == "x"
    assert not any(i.check == "packaging" for i in report.repo_issues)


def test_handler_wrapped_in_helper_call_is_unwrapped(tmp_path):
    # A common real pattern (every tool in xpzouying/xiaohongshu-mcp does
    # this): the handler isn't passed directly, it's wrapped in a call to a
    # cross-cutting helper — panic recovery, logging, etc. — with the real
    # func_literal as one of that call's own arguments.
    write(tmp_path, "server.go", """
        package main

        type echoArgs struct {
            Message string `json:"message" jsonschema:"the message to echo"`
        }

        func withPanicRecovery[T any](name string, handler func(context.Context, *mcp.CallToolRequest, T) (*mcp.CallToolResult, any, error)) func(context.Context, *mcp.CallToolRequest, T) (*mcp.CallToolResult, any, error) {
            return handler
        }

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "echo",
                Description: "Echoes a message back",
            }, withPanicRecovery("echo", func(ctx context.Context, req *mcp.CallToolRequest, args echoArgs) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            }))
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.param_count == 1
    assert not any(i.check == "param_docs" for i in tool.issues)


def test_handler_wrapped_in_helper_with_no_func_literal_is_not_crashed(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "mystery",
                Description: "Uses a fully dynamic handler reference",
            }, wrapHandler(someDynamicLookup(toolID)))
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert findings[0].param_count == 0


def test_mark3labs_builder_style_fully_documented(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            s.AddTool(mcp.NewTool("get_weather",
                mcp.WithDescription("Get the current weather for a city"),
                mcp.WithString("city",
                    mcp.Required(),
                    mcp.Description("The city to get weather for"),
                ),
                mcp.WithNumber("days",
                    mcp.Description("Number of forecast days"),
                ),
            ), weatherHandler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.name == "get_weather"
    assert tool.param_count == 2
    checks = {i.check for i in tool.issues}
    assert "description" not in checks
    assert "param_docs" not in checks


def test_mark3labs_builder_style_partially_undocumented(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            s.AddTool(mcp.NewTool("search",
                mcp.WithDescription("Search for something"),
                mcp.WithString("query", mcp.Required()),
                mcp.WithString("mode", mcp.Description("Search mode")),
            ), searchHandler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.param_count == 2
    param_issue = next(i for i in tool.issues if i.check == "param_docs")
    assert "1/2" in param_issue.message
    assert "builder options" in param_issue.message


def test_mark3labs_tool_name_resolved_via_const(tmp_path):
    write(tmp_path, "server.go", """
        package main

        const (
            ToolPing = "ping"
        )

        func main() {
            s.AddTool(mcp.NewTool(ToolPing,
                mcp.WithDescription("Pings the server"),
            ), pingHandler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert findings[0].name == "ping"


def test_mark3labs_missing_description_flagged(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            s.AddTool(mcp.NewTool("no_desc"), handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert any(i.check == "description" for i in tool.issues)


def test_mark3labs_dynamic_name_is_skipped_not_crashed(tmp_path):
    write(tmp_path, "server.go", """
        package main

        func main() {
            for _, spec := range toolSpecs {
                s.AddTool(mcp.NewTool(spec.Name,
                    mcp.WithDescription(spec.Description),
                ), spec.Handler)
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_server_tool_struct_literal_is_recognized(tmp_path):
    # Verified against a real miss: hashicorp/terraform-mcp-server builds
    # every tool as mark3labs/mcp-go's own `server.ServerTool{Tool: ...,
    # Handler: ...}` struct, returned from a per-tool factory function and
    # registered elsewhere via `AddTool(tool.Tool, tool.Handler)` in a loop —
    # never a literal `AddTool(mcp.NewTool(...), handler)` call site.
    write(tmp_path, "get_state_version.go", """
        package tools

        func GetStateVersion(logger *log.Logger) server.ServerTool {
            return server.ServerTool{
                Tool: mcp.NewTool(
                    "get_state_version",
                    mcp.WithDescription("Retrieves a Terraform state version"),
                    mcp.WithString("state_version_id",
                        mcp.Description("Optional StateVersion id to fetch exact version"),
                    ),
                    mcp.WithString("workspace_id"),
                ),
                Handler: func(ctx context.Context, request mcp.CallToolRequest) (*mcp.CallToolResult, error) {
                    return getStateVersionWithIDHandler(ctx, request, logger)
                },
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.name == "get_state_version"
    assert tool.param_count == 2
    checks = {i.check for i in tool.issues}
    assert "description" not in checks
    param_issue = next(i for i in tool.issues if i.check == "param_docs")
    assert "1/2" in param_issue.message


def test_server_tool_struct_with_dynamic_name_is_skipped(tmp_path):
    write(tmp_path, "server.go", """
        package tools

        func BuildTool(spec ToolSpec) server.ServerTool {
            return server.ServerTool{
                Tool: mcp.NewTool(spec.Name, mcp.WithDescription(spec.Description)),
                Handler: spec.Handler,
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_literal_server_tool_struct_is_recognized(tmp_path):
    # Verified against a real 0-tools miss: containers/kubernetes-mcp-server
    # (official Red Hat repo) never calls `mcp.NewTool(...)` at all — every
    # tool is a project-local `api.ServerTool{Tool: api.Tool{Name: ...,
    # Description: ..., InputSchema: &jsonschema.Schema{...}}, Handler: ...}`
    # struct, fully literal data with no builder call anywhere.
    write(tmp_path, "namespaces.go", """
        package core

        func initNamespaces() []api.ServerTool {
            ret := make([]api.ServerTool, 0)
            ret = append(ret, api.ServerTool{
                Tool: api.Tool{
                    Name:        "namespaces_list",
                    Description: "List all the Kubernetes namespaces in the current cluster",
                    InputSchema: &jsonschema.Schema{
                        Type: "object",
                        Properties: map[string]*jsonschema.Schema{
                            "fieldSelector": {
                                Type:        "string",
                                Description: "Optional field selector",
                            },
                        },
                    },
                },
                Handler: namespacesList,
            })
            return ret
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.name == "namespaces_list"
    assert tool.param_count == 1
    assert tool.has_docstring_params is True


def test_literal_server_tool_slice_elements_are_all_recognized(tmp_path):
    # The other real shape in the same repo: a `[]api.ServerTool{...}` slice
    # returned directly, each element a bare `{Tool: ..., Handler: ...}`
    # literal with the element type elided (same convention as the existing
    # `[]*mcp.Tool{...}` bare-element case, just one level of nesting deeper).
    write(tmp_path, "pods.go", """
        package core

        func initPods() []api.ServerTool {
            return []api.ServerTool{
                {Tool: api.Tool{
                    Name:        "pods_list",
                    Description: "List all the Kubernetes pods",
                    InputSchema: &jsonschema.Schema{Type: "object"},
                }, Handler: podsListInAllNamespaces},
                {Tool: api.Tool{
                    Name:        "pods_delete",
                    Description: "Delete a Kubernetes pod",
                    InputSchema: &jsonschema.Schema{Type: "object"},
                }, Handler: podsDelete},
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert {f.name for f in findings} == {"pods_list", "pods_delete"}


def test_literal_server_tool_with_dynamic_name_is_skipped(tmp_path):
    write(tmp_path, "server.go", """
        package core

        func build(spec ToolSpec) api.ServerTool {
            return api.ServerTool{
                Tool: api.Tool{Name: spec.Name, Description: spec.Description},
                Handler: spec.Handler,
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_sprintf_first_arg_resolved_as_description_regardless_of_other_args(tmp_path):
    # Verified against a real false positive on kubernetes-mcp-server's
    # kubevirt tools: `fmt.Sprintf(fmtString, defaults.ProductName())` was
    # being checked at its *last* argument (the i18n `t(key, fallback)`
    # convention below), which here is a non-literal function call — a
    # completely different Go stdlib contract, where the format string is
    # always first regardless of whether the remaining args are resolvable.
    write(tmp_path, "tool.go", """
        package vm

        func build() api.ServerTool {
            return api.ServerTool{
                Tool: api.Tool{
                    Name: "vm_lifecycle",
                    Description: fmt.Sprintf("Manage %s VirtualMachine lifecycle", defaults.ProductName()),
                },
                Handler: handleLifecycle,
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert findings[0].has_description is True
    checks = {i.check for i in findings[0].issues}
    assert "description" not in checks


def test_same_const_name_declared_twice_with_different_values_is_not_resolved(tmp_path):
    write(tmp_path, "a.go", """
        package main

        const ToolName = "from_file_a"
        """)
    write(tmp_path, "b.go", """
        package main

        const ToolName = "from_file_b"

        func main() {
            s.AddTool(mcp.NewTool(ToolName,
                mcp.WithDescription("Ambiguous tool name"),
            ), handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_factory_wrapped_tool_with_literal_name_is_detected(tmp_path):
    # github/github-mcp-server's own shape: a project-local generic `NewTool`
    # helper, not a literal `.AddTool(...)` call, wrapping the mcp.Tool literal.
    write(tmp_path, "server.go", """
        package main

        type searchArgs struct {
            Query string `json:"query" jsonschema:"search terms"`
        }

        func registerSearch() inventory.ServerTool {
            return NewTool(
                ToolsetMetadataSearch,
                mcp.Tool{
                    Name:        "search_repositories",
                    Description: "Search GitHub repositories",
                },
                scopes.PublicRead(scopes.Repo),
                func(ctx context.Context, deps ToolDependencies, req *mcp.CallToolRequest, args searchArgs) (*mcp.CallToolResult, any, error) {
                    return nil, nil, nil
                },
            )
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    tool = findings[0]
    assert tool.name == "search_repositories"
    assert tool.param_count == 1
    checks = {i.check for i in tool.issues}
    assert "description" not in checks
    assert "param_docs" not in checks


def test_factory_wrapped_tool_with_dynamic_name_is_skipped(tmp_path):
    # The same factory called from a shared single-field-update helper (the
    # real `prUpdateTool` shape) — Name comes from a function parameter, not a
    # literal, so it can't be attributed to any one real tool and is skipped
    # rather than guessed at.
    write(tmp_path, "server.go", """
        package main

        func prUpdateTool(name string) inventory.ServerTool {
            return NewTool(
                ToolsetMetadataPullRequests,
                mcp.Tool{
                    Name:        name,
                    Description: "Updates a field on a pull request",
                },
                scopes.RequireAll(scopes.Repo),
                handler,
            )
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_translation_helper_literal_fallback_resolved_as_description(tmp_path):
    # `t(key, defaultValue string) string` — verified against
    # github-mcp-server's own TranslationHelperFunc signature. The literal
    # fallback is the real text a model sees whenever the key isn't translated.
    write(tmp_path, "server.go", """
        package main

        func main() {
            s.AddTool(mcp.NewTool("list_labels",
                mcp.WithDescription(t("TOOL_LIST_LABELS_DESCRIPTION", "List labels in a repository")),
            ), handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.description_text == "List labels in a repository"
    assert not any(i.check == "description" for i in tool.issues)


def test_translation_helper_dynamic_fallback_not_guessed(tmp_path):
    # When the fallback itself is a variable (built from runtime branching,
    # as in github-mcp-server's search_issues), it's genuinely unresolvable —
    # correctly left blank rather than fabricated.
    write(tmp_path, "server.go", """
        package main

        func registerSearchIssues() inventory.ServerTool {
            return NewTool(
                ToolsetMetadataIssues,
                mcp.Tool{
                    Name:        "search_issues",
                    Description: t("TOOL_SEARCH_ISSUES_DESCRIPTION", toolDescription),
                },
                scopes.PublicRead(scopes.Repo),
                handler,
            )
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.description_text == ""
    assert any(i.check == "description" for i in tool.issues)


def test_plus_concatenated_description_is_resolved(tmp_path):
    # A long description wrapped across multiple `+`-joined string literals —
    # verified against skyhook-io/radar's real tool descriptions, which use
    # this exact style for every tool and were all false-flagged as having
    # no description before this was resolved.
    write(tmp_path, "server.go", """
        package main

        func main() {
            addToolWithRegistry(reg, server, &mcp.Tool{
                Name: "get_dashboard",
                Description: "Use for inventory-style cluster health triage, like " +
                    "`kubectl get all` plus detected problems in one call. " +
                    "Returns resource counts and failing pods.",
            }, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.description_text == (
        "Use for inventory-style cluster health triage, like "
        "`kubectl get all` plus detected problems in one call. "
        "Returns resource counts and failing pods."
    )
    assert not any(i.check == "description" for i in tool.issues)


def test_concatenation_with_non_literal_operand_not_guessed(tmp_path):
    # A description built from a local variable, then concatenated with a
    # trailing literal — the variable's own value isn't tracked, so the
    # whole chain is genuinely unresolvable rather than partially guessed.
    write(tmp_path, "server.go", """
        package main

        func main() {
            addToolWithRegistry(reg, server, &mcp.Tool{
                Name: "diagnose",
                Description: diagnoseDescription + " Extra trailing detail.",
            }, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.description_text == ""
    assert any(i.check == "description" for i in tool.issues)


def test_bare_tool_in_typed_slice_literal_is_detected(tmp_path):
    # `[]*mcp.Tool{ {Name: ..., Description: ...}, ... }` — Go elides the
    # repeated `&mcp.Tool{...}` on each element. Verified against
    # clidey/whodb, where every tool group is defined this way and
    # registered elsewhere by a switch on tool.Name, never a literal
    # AddTool call — these were entirely invisible before.
    write(tmp_path, "server.go", """
        package main

        func toolDefinitions() []*mcp.Tool {
            return []*mcp.Tool{
                {Name: "list_things", Description: "List all the things."},
                {Name: "get_thing", Description: "Get one thing by id."},
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    names = {t.name: t for t in findings}
    assert set(names) == {"list_things", "get_thing"}
    assert names["list_things"].description_text == "List all the things."
    assert not any(i.check == "description" for i in names["list_things"].issues)
    # No handler is available at this site, so params are left unchecked,
    # not guessed — a 0 param_count here means "not checked", not "none".
    assert names["list_things"].param_count == 0


def test_tool_slice_description_resolves_through_const(tmp_path):
    # Long descriptions are commonly pulled into their own package-level
    # const (verified against whodb's descPlatformX constants) — a bare
    # identifier reference in the Description field, not a literal.
    write(tmp_path, "server.go", """
        package main

        const descListThings = `List all the things, with full detail.`

        func toolDefinitions() []*mcp.Tool {
            return []*mcp.Tool{
                {Name: "list_things", Description: descListThings},
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.description_text == "List all the things, with full detail."
    assert not any(i.check == "description" for i in tool.issues)


def test_closure_factory_call_in_slice_is_resolved(tmp_path):
    # `read := func(name, description string) *mcp.Tool { return &mcp.Tool{
    # Name: name, Description: description} }`, then `read("x", "y")` used
    # positionally inside a `[]*mcp.Tool{...}` slice — verified against
    # whodb's `read(...)` helper, which alone defines 35 of its tools this
    # way. Only literal-string call args are resolved.
    write(tmp_path, "server.go", """
        package main

        func toolDefinitions() []*mcp.Tool {
            read := func(name, description string) *mcp.Tool {
                return &mcp.Tool{Name: name, Description: description, Annotations: readOnly(description)}
            }
            return []*mcp.Tool{
                read("list_things", "List all the things."),
                read("get_thing", "Get one thing by id."),
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    names = {t.name: t for t in findings}
    assert set(names) == {"list_things", "get_thing"}
    assert names["get_thing"].description_text == "Get one thing by id."
    assert not any(i.check == "description" for i in names["get_thing"].issues)


def test_closure_factory_call_with_non_literal_arg_not_guessed(tmp_path):
    # Same closure shape as above, but called with a variable rather than a
    # literal — genuinely unresolvable without tracking that variable's
    # value, so correctly left unresolved rather than guessed at.
    write(tmp_path, "server.go", """
        package main

        func toolDefinitions() []*mcp.Tool {
            read := func(name, description string) *mcp.Tool {
                return &mcp.Tool{Name: name, Description: description}
            }
            return []*mcp.Tool{
                read(dynamicName, "List all the things."),
            }
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_closure_with_ambiguous_name_in_file_not_resolved(tmp_path):
    # Two differently-shaped `read := func(...)` closures in the same file —
    # same "don't guess on an ambiguous name" rule used by the const/struct
    # registries elsewhere in this module.
    write(tmp_path, "server.go", """
        package main

        func toolDefinitionsA() []*mcp.Tool {
            read := func(name, description string) *mcp.Tool {
                return &mcp.Tool{Name: name, Description: description}
            }
            return []*mcp.Tool{read("a", "desc a")}
        }

        func toolDefinitionsB() []*mcp.Tool {
            read := func(description, name string) *mcp.Tool {
                return &mcp.Tool{Name: name, Description: description}
            }
            return []*mcp.Tool{read("desc b", "b")}
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_mark3labs_new_tool_var_resolved_at_add_tool_site(tmp_path):
    # `t := mcp.NewTool(...)` one statement earlier, referenced by name at
    # `s.AddTool(t, handler)` — verified against
    # isaacphi/mcp-language-server, where every tool is registered this way
    # and none were detected before this resolution existed.
    write(tmp_path, "server.go", """
        package main

        func main() {
            searchTool := mcp.NewTool("search",
                mcp.WithDescription("Search for things."),
                mcp.WithString("query", mcp.Required(), mcp.Description("The search query")),
            )
            s.AddTool(searchTool, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    tool = findings[0]
    assert tool.name == "search"
    assert tool.description_text == "Search for things."
    assert not any(i.check == "description" for i in tool.issues)


def test_mark3labs_new_tool_var_same_name_in_two_functions_resolved_per_function(tmp_path):
    # The same local name bound to a different NewTool call in each of two
    # functions — each AddTool resolves to its own function's binding.
    write(tmp_path, "server.go", """
        package main

        func registerA() {
            t := mcp.NewTool("tool_a", mcp.WithDescription("A"))
            s.AddTool(t, handlerA)
        }

        func registerB() {
            t := mcp.NewTool("tool_b", mcp.WithDescription("B"))
            s.AddTool(t, handlerB)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [(f.name, f.description_text) for f in findings] == [("tool_a", "A"), ("tool_b", "B")]


def test_mark3labs_new_tool_var_reassigned_resolves_each_add_tool(tmp_path):
    # `tool := mcp.NewTool(...)`, then `tool = mcp.NewTool(...)` for the next
    # one (achetronic/mcp-forge). Before, the second AddTool resolved to the
    # first binding: the first tool was reported twice, with a false
    # duplicate-name warning.
    write(tmp_path, "server.go", """
        package main

        func addTools() {
            tool := mcp.NewTool("hello_world", mcp.WithDescription("Say hello"))
            s.AddTool(tool, handleHello)

            tool = mcp.NewTool("whoami", mcp.WithDescription("Who am I"))
            s.AddTool(tool, handleWhoami)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [(f.name, f.line) for f in findings] == [("hello_world", 6), ("whoami", 9)]


def test_mark3labs_new_tool_var_bound_in_branch_not_resolved(tmp_path):
    # The binding that reaches AddTool depends on a branch — left unresolved
    # rather than guessed at.
    write(tmp_path, "server.go", """
        package main

        func addTools(admin bool) {
            t := mcp.NewTool("basic", mcp.WithDescription("Basic"))
            if admin {
                t = mcp.NewTool("admin", mcp.WithDescription("Admin"))
            }
            s.AddTool(t, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_add_tool_with_unresolvable_identifier_is_skipped_not_crashed(tmp_path):
    # `s.AddTool(someVar, handler)` where someVar isn't bound to a NewTool
    # call anywhere in the file (e.g. it's a server.ServerTool or something
    # else entirely) — correctly skipped, not guessed at or crashed on.
    write(tmp_path, "server.go", """
        package main

        func main() {
            someVar := buildToolSomehow()
            s.AddTool(someVar, handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_cjk_description_is_not_falsely_flagged_as_too_short(tmp_path):
    # Real bug found on xpzouying/xiaohongshu-mcp (15.6k★) itself, the repo
    # that motivated this analyzer's own handler-unwrapping support above: a
    # complete, well-formed Chinese description is only 9 raw characters,
    # under the 10-char threshold calibrated for English character density.
    # Fixed via description_display_width (wcwidth-style: a Wide/Fullwidth
    # char counts as 2 columns), shared with the Python/TS analyzers.
    write(tmp_path, "server.go", """
        package main

        func main() {
            mcp.AddTool(server, &mcp.Tool{
                Name:        "check_login",
                Description: "检查小红书登录状态",
            }, func(ctx context.Context, req *mcp.CallToolRequest, args any) (*mcp.CallToolResult, any, error) {
                return nil, nil, nil
            })
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert findings[0].issues == []


def test_mark3labs_new_tool_built_in_a_helper_is_found(tmp_path):
    # 2026-09-30 mcp-go sweep: most repos build the tool in a helper or
    # another file and register it where the call can't be traced back
    # (seekrays/mcp-monitor: `s.AddTool(cpu.NewTool(), cpu.Handler)`).
    # Recall was 954 of 1,765 tools across 175 repos.
    write(tmp_path, "cpu/tool.go", """
        package cpu

        import "github.com/mark3labs/mcp-go/mcp"

        func NewTool() mcp.Tool {
            return mcp.NewTool("get_cpu_info",
                mcp.WithDescription("Get CPU model, cores and current usage."),
                mcp.WithBoolean("per_cpu", mcp.Description("Report each core separately")),
                mcp.WithNumber("interval"),
            )
        }
        """)
    write(tmp_path, "main.go", """
        package main

        import "github.com/mark3labs/mcp-go/server"

        func main() {
            s := server.NewMCPServer("monitor", "1.0.0")
            s.AddTool(cpu.NewTool(), cpu.Handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [f.name for f in findings] == ["get_cpu_info"]
    tool = findings[0]
    assert tool.param_count == 2
    assert [i.check for i in tool.issues] == ["param_docs"]  # interval has no Description


def test_aliased_mark3labs_import_and_bare_tool_literal_are_found(tmp_path):
    write(tmp_path, "tools.go", """
        package tools

        import mcpgo "github.com/mark3labs/mcp-go/mcp"

        var search = mcpgo.NewTool("search", mcpgo.WithDescription("Search the index for a phrase."))

        func Health() mcpgo.Tool {
            return mcpgo.Tool{Name: "health_check", Description: ""}
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    by_name = {f.name: f for f in findings}
    assert set(by_name) == {"search", "health_check"}
    assert [i.check for i in by_name["health_check"].issues] == ["description"]


def test_new_tool_from_another_package_is_not_mcp_go(tmp_path):
    # Only the package imported from github.com/mark3labs/mcp-go/mcp counts:
    # a repo-local `internal/mcp` package (adrianco/retort) or another
    # library's NewTool must not be read as mcp-go.
    write(tmp_path, "agent.go", """
        package agent

        import (
            "example.com/agentkit/tools"
            "example.com/app/internal/mcp"
        )

        var a = tools.NewTool("summarize", handler)
        var b = mcp.NewTool("lookup", mcp.WithDescription("Look up a record by id."))
        var c = &mcp.Tool{Name: "player"}
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_new_tool_also_registered_directly_is_counted_once(tmp_path):
    write(tmp_path, "main.go", """
        package main

        import (
            "github.com/mark3labs/mcp-go/mcp"
            "github.com/mark3labs/mcp-go/server"
        )

        func main() {
            s := server.NewMCPServer("demo", "1.0.0")
            s.AddTool(mcp.NewTool("echo", mcp.WithDescription("Echo the input text back.")), echo)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [f.name for f in findings] == ["echo"]


def test_very_long_string_concat_chain_does_not_crash(tmp_path):
    # Bug #92: a `"a" + "b" + ...` chain of a few thousand literals overflowed
    # the recursion limit (JustVugg/tools-factory, kris-hansen/comanda).
    chain = " + ".join(['"x"'] * 5000)
    write(tmp_path, "server.go", f"""
        package main

        func main() {{
            mcp.AddTool(server, &mcp.Tool{{
                Name:        "big",
                Description: {chain},
            }}, handler)
        }}
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [t.name for t in findings] == ["big"]
    assert "description" not in {i.check for i in findings[0].issues}


def test_tools_built_through_a_new_tool_forwarder_are_found(tmp_path):
    # bug #138: chronosphere-mcp builds all 40 tools through
    # tools.NewMetadata(name, opts...) -> mcp.NewTool(name, opts...), and 0 were found
    write(tmp_path, "pkg/tools/tools.go", """
        package tools

        import "github.com/mark3labs/mcp-go/mcp"

        func NewMetadata(name string, opts ...mcp.ToolOption) Metadata {
            mcpTool := mcp.NewTool(name, opts...)
            return Metadata{Name: name, Description: mcpTool.Description}
        }
        """)
    write(tmp_path, "pkg/generated/dashboards.gen.go", """
        package generated

        import (
            "github.com/mark3labs/mcp-go/mcp"
            "example.com/x/pkg/tools"
        )

        func Tools() []tools.MCPTool {
            return []tools.MCPTool{{
                Metadata: tools.NewMetadata("get_dashboard",
                    mcp.WithDescription("Get a dashboard"),
                    mcp.WithString("slug", mcp.Required(), mcp.Description("Dashboard slug")),
                ),
            }}
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert [f.name for f in findings] == ["get_dashboard"]
    assert findings[0].param_count == 1
    assert findings[0].has_description
    assert not findings[0].issues


def test_function_that_builds_its_own_tool_name_is_not_a_forwarder(tmp_path):
    write(tmp_path, "server.go", """
        package main

        import "github.com/mark3labs/mcp-go/mcp"

        func helper(prefix string, opts ...mcp.ToolOption) mcp.Tool {
            return mcp.NewTool(prefix + "_tool", opts...)
        }

        func main() {
            _ = helper("db", mcp.WithDescription("x"))
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert findings == []


def test_empty_builder_param_description_counts_as_undocumented(tmp_path):
    # bug #139: generated code emits mcp.Description("") for fields with no doc comment
    write(tmp_path, "server.go", """
        package main

        import "github.com/mark3labs/mcp-go/mcp"

        func main() {
            s.AddTool(mcp.NewTool("get_slo",
                mcp.WithDescription("Get an SLO"),
                mcp.WithString("slug", mcp.Description("")),
                mcp.WithString("team", mcp.Description(teamDoc)),
            ), handler)
        }
        """)
    findings, _ = find_go_tools(tmp_path)
    assert len(findings) == 1
    assert [i.message[:4] for i in findings[0].issues if i.check == "param_docs"] == ["1/2 "]
