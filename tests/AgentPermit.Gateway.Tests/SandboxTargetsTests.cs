using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using AgentPermit.Gateway.Adapters;
using AgentPermit.Gateway.Contracts;
using AgentPermit.Gateway.ControlPlane;
using AgentPermit.Gateway.Domain;
using AgentPermit.Gateway.Persistence;
using AgentPermit.Gateway.Registry;
using AgentPermit.Gateway.Simulator;
using Microsoft.AspNetCore.Hosting;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;

namespace AgentPermit.Gateway.Tests;

/// <summary>
/// Connected systems on a fresh gateway. Every target system the action catalogue names starts connected to
/// the sandbox, so each action runs end to end before any real system is wired up. And an allowed action
/// whose target has nothing connected fails cleanly: no server error, and the request is not left half-way.
/// </summary>
public sealed class SandboxTargetsTests
{
    private const string LeaveAction = "LeaveRequest.Approve";   // HR catalogue action, target system HRIS
    private const string LeaveTarget = "HRIS";

    // ================================================================ what a fresh gateway starts with

    [Fact]
    public async Task FreshGateway_ConnectsEveryTargetTheCatalogueNames()
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();

        var connected = await TargetsAsync(client);
        var named = factory.Services.GetRequiredService<IActionRegistry>().All()
            .Select(a => a.TargetSystem).Distinct(StringComparer.OrdinalIgnoreCase).ToList();

        Assert.True(named.Count >= 20, $"expected the whole catalogue's target systems, got {named.Count}");
        foreach (var code in named)
        {
            Assert.True(connected.TryGetValue(code, out var target), $"nothing is connected for {code}");
            Assert.True(target.GetProperty("enabled").GetBoolean(), $"{code} is not enabled");
            // Refunds keep the built-in simulator; everything else starts on the sandbox.
            var expected = string.Equals(code, SimulatorRefundAdapter.Code, StringComparison.OrdinalIgnoreCase)
                ? SimulatorRefundAdapter.Code
                : SandboxActionAdapter.Code;
            Assert.Equal(expected, target.GetProperty("adapterType").GetString());
        }
        // Nothing is connected that no action uses.
        Assert.Equal(named.Count, connected.Count);

        // A sandbox calls nothing, so it adds no consequence class of its own: each action keeps its own.
        var hris = await factory.Services.GetRequiredService<ITargetSystemStore>().GetAsync(LeaveTarget, CancellationToken.None);
        Assert.Null(hris!.ConsequenceTier);
        Assert.Contains(LeaveAction, hris.AllowedActions);
    }

    [Fact]
    public async Task CatalogueAction_RunsEndToEnd_ThroughTheSandbox()
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();
        await PublishAsync(client, LeavePolicy("9.1.0", "ALLOW"));

        var resp = await client.PostAsJsonAsync("/api/actions/request", LeaveRequest());
        resp.EnsureSuccessStatusCode();
        var body = await resp.Content.ReadFromJsonAsync<ActionResponseDto>();

        Assert.Equal("ALLOW", body!.Decision);
        Assert.Equal("SUCCEEDED", body.Status);
        Assert.NotNull(body.Receipt);
        Assert.Equal("Succeeded", body.Receipt!.ExecutionStatus);
        Assert.StartsWith("SBX-", body.TargetResourceId);

        // The result says in so many words that no real system was called.
        using var result = JsonDocument.Parse(body.Result!);
        Assert.True(result.RootElement.GetProperty("sandbox").GetBoolean());
        Assert.Equal(LeaveAction, result.RootElement.GetProperty("actionId").GetString());
        Assert.Equal(LeaveTarget, result.RootElement.GetProperty("targetSystem").GetString());
        Assert.Equal(0, factory.Services.GetRequiredService<IRefundLedger>().Count);
    }

    [Fact]
    public async Task ApprovedCatalogueAction_RunsThroughTheSandbox()
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();
        await PublishAsync(client, LeavePolicy("9.1.1", "REQUIRE_APPROVAL"));

        var created = await (await client.PostAsJsonAsync("/api/actions/request", LeaveRequest()))
            .Content.ReadFromJsonAsync<ActionResponseDto>();
        Assert.Equal("REQUIRE_APPROVAL", created!.Decision);

        var approve = await ApproveAsync(client, created.ApprovalRequestId!.Value);
        approve.EnsureSuccessStatusCode();
        var decided = await approve.Content.ReadFromJsonAsync<ApprovalDecisionResponseDto>();
        Assert.Equal(ApprovalOutcome.Executed, decided!.Outcome);
        Assert.StartsWith("SBX-", decided.Receipt!.TargetResourceId);
        Assert.Equal("SUCCEEDED", (await StatusAsync(client, created.ActionRequestId!.Value)).Status);
    }

    [Fact]
    public async Task SandboxConnections_CanBeSwitchedOff()
    {
        using var factory = new GatewayFactory();
        using var plain = factory.WithWebHostBuilder(b => b.UseSetting("Registry:SeedSandboxTargets", "false"));
        var client = plain.CreateClient();

        // Only the refund simulator, as before this gateway connected sandboxes.
        var connected = await TargetsAsync(client);
        Assert.Equal(new[] { SimulatorRefundAdapter.Code }, connected.Keys.ToArray());
    }

    // Integration Health lists every connected system: a sandbox must not read like a healthy real one.
    [Fact]
    public async Task SandboxHealth_SaysThatNoRealSystemIsCalled()
    {
        var health = await new SandboxActionAdapter(NullLogger<SandboxActionAdapter>.Instance).CheckHealthAsync(CancellationToken.None);

        Assert.True(health.Healthy);
        Assert.Contains("no real system", health.Message);
    }

    [Fact]
    public void SandboxConnections_CoverEachNamedTargetOnce_ExceptThoseConnectedAnotherWay()
    {
        var actions = new[]
        {
            Definition("Refund.Issue", "REFUND_SIMULATOR"),
            Definition("Ticket.Create", "ITSM"),
            Definition("Ticket.Close", "itsm"),
            Definition("Payment.Issue", "FINANCE_AP"),
            Definition("Vendor.Lookup", "FINANCE_READ"),
            Definition("No.Target", ""),
        };

        // The refund simulator has its own adapter; the finance pair belongs to a configured business database.
        var targets = SandboxTargets.For(actions, new[] { SimulatorRefundAdapter.Code }.Concat(SqlFinanceAdapter.Targets));

        var itsm = Assert.Single(targets);
        Assert.Equal("ITSM", itsm.TargetSystemCode);
        Assert.Equal(SandboxActionAdapter.Code, itsm.AdapterType);
        Assert.True(itsm.Enabled);
        Assert.Null(itsm.ConsequenceTier);
        Assert.Equal(new[] { "Ticket.Close", "Ticket.Create" }, itsm.AllowedActions);

        // With nothing left out, every named target gets a connection.
        Assert.Equal(new[] { "FINANCE_AP", "FINANCE_READ", "ITSM", "REFUND_SIMULATOR" },
            SandboxTargets.For(actions).Select(t => t.TargetSystemCode).ToArray());
    }

    // ================================================================ nothing connected: a clean failure

    [Theory]
    [InlineData(false)]   // the connection was deleted
    [InlineData(true)]    // the connection was switched off
    public async Task AllowedAction_WithNoSystemConnected_FailsCleanly(bool switchedOff)
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();
        await PublishAsync(client, LeavePolicy("9.1.2", "ALLOW"));
        if (switchedOff)
            (await client.PutAsJsonAsync($"/api/admin/targets/{LeaveTarget}",
                new { displayName = "HRIS (sandbox)", adapterType = SandboxActionAdapter.Code, enabled = false })).EnsureSuccessStatusCode();
        else
            Assert.Equal(HttpStatusCode.NoContent, (await client.DeleteAsync($"/api/admin/targets/{LeaveTarget}")).StatusCode);

        var request = LeaveRequest();
        var resp = await client.PostAsJsonAsync("/api/actions/request", request);

        // Not a server error: a clean "allowed, but it did not run" that the agent can relay.
        Assert.Equal(HttpStatusCode.OK, resp.StatusCode);
        var body = await resp.Content.ReadFromJsonAsync<ActionResponseDto>();
        Assert.Equal("ALLOW", body!.Decision);
        Assert.Equal("FAILED", body.Status);
        Assert.Equal("TARGET_NOT_CONNECTED", body.ReasonCode);
        Assert.Contains($"No system is connected for target '{LeaveTarget}'", body.Reason);
        Assert.Null(body.Receipt);
        Assert.Null(body.TargetResourceId);

        // The request is finished, not left waiting to execute.
        Assert.Equal("FAILED", (await StatusAsync(client, body.ActionRequestId!.Value)).Status);

        // Asking again with the same key gets that answer back; nothing runs on the second ask either.
        var again = await (await client.PostAsJsonAsync("/api/actions/request", request))
            .Content.ReadFromJsonAsync<ActionResponseDto>();
        Assert.True(again!.Replayed);
        Assert.Equal("FAILED", again.Status);

        // The attempt is on record as one failed execution, where an operator will look for it.
        var executions = await factory.Services.GetRequiredService<IAgentPermitStore>()
            .ListRecentExecutionsAsync(10, CancellationToken.None);
        var execution = Assert.Single(executions);
        Assert.Equal(ExecutionStatus.Failed, execution.Status);
        Assert.Equal("TARGET_NOT_CONNECTED", execution.ErrorCode);
    }

    [Fact]
    public async Task Target_SetToAnAdapterTypeTheGatewayLacks_FailsCleanly()
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();
        await PublishAsync(client, LeavePolicy("9.1.3", "ALLOW"));
        (await client.PutAsJsonAsync($"/api/admin/targets/{LeaveTarget}",
            new { displayName = "HR mainframe", adapterType = "MAINFRAME", enabled = true })).EnsureSuccessStatusCode();

        var resp = await client.PostAsJsonAsync("/api/actions/request", LeaveRequest());

        Assert.Equal(HttpStatusCode.OK, resp.StatusCode);
        var body = await resp.Content.ReadFromJsonAsync<ActionResponseDto>();
        Assert.Equal("FAILED", body!.Status);
        Assert.Equal("TARGET_NOT_CONNECTED", body.ReasonCode);
        Assert.Contains("MAINFRAME", body.Reason);
    }

    [Fact]
    public async Task ApprovedAction_WithNoSystemConnected_EndsFailed_NotStuck()
    {
        using var factory = new GatewayFactory();
        var client = factory.CreateClient();
        await PublishAsync(client, LeavePolicy("9.1.4", "REQUIRE_APPROVAL"));
        Assert.Equal(HttpStatusCode.NoContent, (await client.DeleteAsync($"/api/admin/targets/{LeaveTarget}")).StatusCode);

        var created = await (await client.PostAsJsonAsync("/api/actions/request", LeaveRequest()))
            .Content.ReadFromJsonAsync<ActionResponseDto>();
        Assert.Equal("REQUIRE_APPROVAL", created!.Decision);

        // The approver is told plainly that it could not run.
        var approve = await ApproveAsync(client, created.ApprovalRequestId!.Value);
        Assert.Equal(HttpStatusCode.BadGateway, approve.StatusCode);
        using var problem = JsonDocument.Parse(await approve.Content.ReadAsStringAsync());
        Assert.Contains($"No system is connected for target '{LeaveTarget}'", problem.RootElement.GetProperty("detail").GetString());

        // And the request ends FAILED instead of staying APPROVED for ever.
        Assert.Equal("FAILED", (await StatusAsync(client, created.ActionRequestId!.Value)).Status);
    }

    // ================================================================ helpers

    /// <summary>A rule set with one rule: what the gateway decides for a leave request.</summary>
    private static object LeavePolicy(string version, string decision) => new
    {
        policyCode = "Leave.SandboxTargets",
        version,
        defaultDecision = "DENY",
        rules = new object[]
        {
            new
            {
                id = "leave-requests", name = "Leave requests", priority = 10, actionId = LeaveAction, decision,
                approverRoles = decision == "REQUIRE_APPROVAL" ? new[] { "HrApprover" } : Array.Empty<string>(),
                conditions = Array.Empty<object>()
            }
        }
    };

    private static Dictionary<string, object?> LeaveRequest() => new()
    {
        ["actionId"] = LeaveAction,
        ["agentId"] = RequestBuilder.RegisteredAgentId,
        ["correlationId"] = Guid.NewGuid().ToString(),
        ["idempotencyKey"] = $"idem-{Guid.NewGuid():N}",
        ["parameters"] = new { employeeId = "E-1001", fromDate = "2027-01-04", toDate = "2027-01-08" }
    };

    private static ActionDefinition Definition(string actionId, string targetSystem)
        => new() { ActionId = actionId, TargetSystem = targetSystem };

    private static async Task PublishAsync(HttpClient client, object snapshot)
        => (await client.PostAsJsonAsync("/api/policies/publish", snapshot)).EnsureSuccessStatusCode();

    private static Task<HttpResponseMessage> ApproveAsync(HttpClient client, Guid approvalId)
        => client.PostAsJsonAsync($"/api/approvals/{approvalId}/approve",
            new ApprovalDecisionRequestDto { ApproverId = "alice@contoso.com", Comment = "ok" });

    private static async Task<ActionStatusDto> StatusAsync(HttpClient client, Guid actionRequestId)
        => (await (await client.GetAsync($"/api/actions/{actionRequestId}")).Content.ReadFromJsonAsync<ActionStatusDto>())!;

    /// <summary>The Target System Registry as the admin API lists it, by target system code.</summary>
    private static async Task<Dictionary<string, JsonElement>> TargetsAsync(HttpClient client)
    {
        using var doc = JsonDocument.Parse(await (await client.GetAsync("/api/admin/targets")).Content.ReadAsStringAsync());
        return doc.RootElement.EnumerateArray().ToDictionary(
            t => t.GetProperty("targetSystemCode").GetString()!, t => t.Clone(), StringComparer.OrdinalIgnoreCase);
    }
}
